"""The commands and the command line."""
import argparse
import concurrent.futures as cf
import errno
import os
import sys
import threading
import time
import webbrowser

from .core import (CMD, Fatal, HttpError, ItemError, PROGRESS, STATE_LOCK, all_records, describe, free_space, log,
                   log_dots, lp, mb, read_json, set_tag, state_dir_of, take_lock, vstr, write_json)
from .net import Net
from .settings import defaults_text, load_config
from .accounts import Session, account_label, list_accounts, login_with_pasted, pick_accounts
from .fab import (LABEL, add_category_paths, add_store_details, build_plan, extra_items, fetch_library, file_done,
                  existing_folders, format_files, incomplete_downloads, format_wanted, get_category_tree, get_formats, item_dir, listing_uid, print_plan,
                  refresh_item_json)
from .download import pack_size, sync_format_file, sync_item
from .webui import choose_items, cmd_config, cmd_interactive


def cmd_login(cfg, net, args):
    url = cfg["endpoints"]["login"]
    log("1. Sign in to your Epic account in the browser window that opens.")
    log("   If it does not open, go to:\n   %s" % url)
    log("2. After signing in the page shows a short block of text with an")
    log("   \"authorizationCode\". Copy that code (or the whole text) and paste it here.")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    return login_with_pasted(cfg, net, input("\nauthorizationCode: "))


def cmd_accounts(cfg, net, args):
    accts = list_accounts()
    if not accts:
        log("Not signed in. Run: " + CMD + " login")
    for a in accts:
        log("  %s" % account_label(a))
    return 0


def cmd_logout(cfg, net, args):
    accts = pick_accounts(args.account)
    if len(accts) > 1 and not args.all:
        raise Fatal("%d accounts are signed in (%s). Name one with --account NAME, or use --all."
                    % (len(accts), ", ".join(account_label(a) for a in accts)))
    for a in accts:
        Session(cfg, net, a).logout()
    return 0


def disk_full(e):
    return isinstance(e, OSError) and (e.errno == errno.ENOSPC or getattr(e, "winerror", None) in (39, 112))


def guarded(fn, on_error):
    """Run one step for one item. A failure of that item is reported to on_error(text) and the run goes on;
    only a full disk, a refusal streak, Stop or Ctrl+C end the run."""
    try:
        return fn()
    except Fatal:
        raise
    except Exception as e:
        if disk_full(e):
            raise Fatal("The download drive is full (%s). Free some space and run again." % e)
        on_error(describe(e))
        return None


def load_rows(cfg, net, args):
    """Read the libraries and work out what to do: (state_dir, state, rows, sessions)."""
    state_dir = state_dir_of(cfg)
    os.makedirs(lp(state_dir), exist_ok=True)
    state = read_json(os.path.join(state_dir, "state.json"), {"assets": {}})
    sessions = [Session(cfg, net, a) for a in pick_accounts(getattr(args, "account", None))]
    items, owner = [], {}
    for i, sess in enumerate(sessions):
        PROGRESS.phase("Reading your library" + (" (%s)" % sess.label if len(sessions) > 1 else ""),
                       total=len(sessions), done=i, unit="accounts")
        log("Reading library%s..." % (" of " + sess.label if len(sessions) > 1 else ""))
        mine = fetch_library(cfg, sess, state_dir, cached=args.cached)
        for n, it in enumerate(mine):
            it["_order"] = i + n / len(mine)                # account by account, each in Fab's order
        fresh = [it for it in mine if it["assetId"] not in owner]
        for it in fresh:
            owner[it["assetId"]] = sess
            it["_account"] = sess.label
        items.extend(fresh)
        if len(sessions) > 1:
            log("  %s: %d items, %d of them not in an account read before it"
                % (sess.label, len(mine), len(fresh)))
    known = {u.lower() for u in (listing_uid(it) for it in items) if u}
    items = items + extra_items(cfg, net, state_dir, known)
    # an item renamed on Fab keeps the folder it was downloaded into
    folders = existing_folders(cfg)
    for it in items:
        here = folders.get(it["assetId"][:8].lower()) or []
        if len(here) == 1 and here[0] != os.path.basename(item_dir(cfg, it)):
            it["_dir"] = here[0]
    # Fab's category hierarchy: looked up for the checklist and for --category; otherwise only if saved before
    add_category_paths(items, get_category_tree(
        cfg, net, state_dir, look_up=args.command in ("plan", "list") or bool(getattr(args, "category", None))))
    selected = None
    if getattr(args, "incomplete", False):
        selected = {e["id"] for e in incomplete_downloads(cfg, items)}
        log("Only the %d items with downloads that were started and not finished" % len(selected))
    elif getattr(args, "selected", False):
        selected = set(read_json(os.path.join(state_dir, "selection.json"), {}).get("assetIds") or [])
        if not selected:
            raise Fatal("No items have been chosen yet. Pick them with:  " + CMD + " plan --choose")
        log("Only the %d items chosen with plan --choose" % len(selected))
    rows = build_plan(cfg, items, state, getattr(args, "only", None), getattr(args, "category", None), selected)
    if getattr(args, "updates", False):
        rows = [r for r in rows if r.get("update")]
        log("Only the %d packs with an update" % len(rows))
    if getattr(args, "category", None):
        log("Only items in: %s" % ", ".join(args.category))
    for r in rows:
        r["sess"] = owner.get(r["item"]["assetId"], sessions[0])
    if not format_wanted(cfg, "unreal-engine"):
        for r in rows:
            r["pv"] = None
    return state_dir, state, rows, sessions


def pending_files(cfg, net, state_dir, state, r, verify=False):
    """(listing id, [(code, format name, file)]) of the other formats of one item still to download."""
    uid = listing_uid(r["item"])
    if not uid or not ("*" in cfg["formats"] or any(c != "unreal-engine" for c in cfg["formats"])):
        return uid, []
    files = format_files(cfg, get_formats(cfg, net, state_dir, uid))
    return uid, [x for x in files if verify or not file_done(cfg, r["item"], state, x[0], x[2])]


def cmd_list(cfg, net, args):
    _, _, rows, _ = load_rows(cfg, net, args)
    print_plan(cfg, rows, detail=True)
    log("\n'plan' also looks up the other formats (FBX, glTF, ...) of every item.")
    return 0


def cmd_plan(cfg, net, args):
    state_dir, state, rows, sessions = load_rows(cfg, net, args)
    print_plan(cfg, rows, detail=True)
    ue_rows = [r for r in rows if r["pv"] and not r["done"]]
    ue_bytes, ue_unknown = 0, []
    if ue_rows:
        log("\nLooking up Unreal Engine pack sizes (two requests per pack not looked up recently)...")
        PROGRESS.phase("Looking up Unreal Engine pack sizes", total=len(ue_rows), unit="packs")
        for i, r in enumerate(ue_rows, 1):
            def problem(text, r=r):
                ue_unknown.append("  %s: %s" % (r["item"].get("title"), text))
                r["problem"] = text
            got = guarded(lambda: pack_size(cfg, r["sess"], net, state_dir, r["item"], r["pv"]), problem)
            if got:
                ue_bytes += got[0]
                r["need"] = r.get("need", 0) + got[0]
                r["ue_size"] = got[0]
            PROGRESS.step(i)
            log_dots(i, len(ue_rows))
        for line in ue_unknown:
            log(line)
    log("\nUnreal Engine packs still to download:")
    log("  %5d packs  %10s" % (len(ue_rows), mb(ue_bytes)))
    per, nosize = {}, 0
    if "*" in cfg["formats"] or any(c != "unreal-engine" for c in cfg["formats"]):
        log("\nLooking up other formats (one request per item not looked up recently)...")
        PROGRESS.phase("Looking up other formats", total=len(rows), unit="items")
        unknown, problems = 0, []
        for i, r in enumerate(rows, 1):
            def problem(text, r=r):
                problems.append("  %s: %s" % (r["item"].get("title"), text))
                r["problem"] = text
            got = guarded(lambda: pending_files(cfg, net, state_dir, state, r), problem)
            if got:
                uid, files = got
                unknown += 0 if uid else 1
                for code, _, f in files:
                    n, size = per.get(code, (0, 0))
                    per[code] = (n + 1, size + (f.get("fileSize") or 0))
                    nosize += 0 if f.get("fileSize") else 1
                    r["need"] = r.get("need", 0) + (f.get("fileSize") or 0)
                    r.setdefault("other", []).append({"format": code, "size": f.get("fileSize")})
                r["todo"] = bool(files)
            PROGRESS.step(i)
            log_dots(i, len(rows))
        for line in problems:
            log(line)
        log("\nOther formats still to download:")
        for code in sorted(per):
            log("  %5d files  %10s  %s" % (per[code][0], mb(per[code][1]), code))
        if not per:
            log("  none")
        if unknown:
            log("  (%d items have no listing id in the library data, so their other formats cannot be looked up)"
                % unknown)
    other_bytes = sum(v[1] for v in per.values())
    pending = [r for r in rows if r.get("todo") or (r["pv"] and not r["done"])]
    PROGRESS.phase("Plan ready", total=1, done=1)
    PROGRESS.count(toDownload=ue_bytes + other_bytes, items=len(pending))
    have = sum(v.get("bytes") or 0 for v in all_records(state))
    log("\nSpace:")
    log("  %10s  still to download (Unreal Engine %s, other formats %s)"
        % (mb(ue_bytes + other_bytes), mb(ue_bytes), mb(other_bytes)))
    log("  %10s  already downloaded" % mb(have))
    log("  %10s  everything together" % mb(have + ue_bytes + other_bytes))
    free = free_space(cfg["output_dir"])
    if free is not None:
        log("  %10s  free on the output drive" % mb(free))
    if ue_unknown or nosize:
        log("  (not counted, size unknown: %d Unreal Engine packs, %d other files)" % (len(ue_unknown), nosize))
    if pending:
        types, subs = {}, {}
        for r in pending:
            t = r["item"].get("listingType") or "(no type)"
            n, size = types.get(t, (0, 0))
            types[t] = (n + 1, size + r.get("need", 0))
            for c in r["item"].get("categories") or []:
                if c.get("name"):
                    subs[c["name"]] = subs.get(c["name"], 0) + 1
        log("\nNot yet downloaded, by type:")
        for t in sorted(types, key=lambda t: -types[t][1]):
            log("  %5d items  %10s  %s" % (types[t][0], mb(types[t][1]), t))
        if subs:
            log("\nSub-categories of those (items): " + ", ".join(
                "%s (%d)" % (c, subs[c]) for c in sorted(subs, key=lambda c: (-subs[c], c))))
        if not args.choose:
            log("\nTo plan or download just some of them, add --category NAME (a type or a sub-category;"
                "\nrepeat it or separate names with commas), for example:  sync --category \"%s\""
                "\nor pick them one by one in a checklist:  plan --choose"
                % max(types, key=lambda t: (t != "(no type)", types[t][0])))
    if not args.choose:
        return 0
    if not pending:
        log("\nNothing left to download, so there is nothing to choose from.")
        return 0
    if choose_items(cfg, state_dir, pending, len(sessions) > 1, getattr(args, "chooser", None)):
        log("\nStarting the download of the chosen items...\n")
        again = ["sync", "--selected", "--cached"] + (["--account", args.account] if args.account else [])
        return cmd_sync(cfg, net, build_parser().parse_args(again))
    return 0


def cmd_refresh(cfg, net, args):
    state_dir, _, rows, _ = load_rows(cfg, net, args)
    with take_lock(state_dir):
        refresh_item_json(cfg, net, state_dir, rows, everything=args.all, report=True)
    return 0


def cmd_sync(cfg, net, args):
    state_dir, state, rows, _ = load_rows(cfg, net, args)
    print_plan(cfg, rows, detail=False)
    log()
    limit = args.limit if args.limit is not None else cfg["max_items_per_run"]
    if limit:
        log("This run stops after %d items (max_items_per_run / --limit)." % limit)
    with take_lock(state_dir):
        return download_rows(cfg, net, args, state_dir, state, rows, limit)


def download_rows(cfg, net, args, state_dir, state, rows, limit):
    refresh_item_json(cfg, net, state_dir, rows)
    written = [0]
    failed, worked = [], 0

    def tally(n):
        with STATE_LOCK:
            written[0] += n or 0
            PROGRESS.count(written=written[0])

    packs = cfg["network"]["max_packs_at_once"]
    if packs > 1:
        log("Up to %d items are worked on at the same time; their lines start with the item's number." % packs)
    state.setdefault("files", {})
    marker = os.path.join(state_dir, "in-progress.json")
    prev = read_json(marker, {})
    resume = [x.get("assetId") for x in (prev.get("items") or ([prev] if prev.get("assetId") else []))]
    resume = [a for a in resume if any(r["item"]["assetId"] == a for r in rows)]
    if resume:
        log("The last run was interrupted; picking up where it stopped.")
        rows.sort(key=lambda r: r["item"]["assetId"] not in resume)     # those items first, rest in order
    PROGRESS.phase("Downloading", total=len(rows), unit="items checked")
    PROGRESS.planned = {r["item"]["assetId"] for r in rows}      # their partial data is work in progress
    PROGRESS.count(worked=0, failed=0, written=0)
    active = {}                         # items being worked on right now; mirrored in the marker file
    gate = threading.Semaphore(packs)

    def mark():
        with STATE_LOCK:
            write_json(marker, {"items": list(active.values())})

    def job(num, r, uid, files, ue_work):
        it = r["item"]
        title = it.get("title")
        finished = False

        def failure(text):
            log("  FAILED: %s" % text)
            failed.append((title, text))

        try:
            log("[%d] %s" % (num, title))
            PROGRESS.item(num, title=title, done=0, total=0, unit="", step="starting")
            if packs > 1:
                set_tag("[%d]" % num)
            add_store_details(cfg, net, state_dir, it)
            if ue_work:
                log("  Unreal Engine %s (%s)" % (vstr(r["ev"]), LABEL[r["reason"]]))
                got = guarded(lambda: sync_item(cfg, r["sess"], net, it, r["pv"], r["ev"], r["reason"], state_dir,
                                                state, key=num), failure)
                if got:
                    log("  complete (%d files, %s written)" % (got[0], mb(got[1])))
                    tally(got[1])
            for code, fmt_name, f in files:
                tally(guarded(lambda: sync_format_file(cfg, r["sess"], net, it, uid, code, fmt_name, f, state_dir,
                                                       state, args.verify, key=num), failure))
            finished = True
        except BaseException:
            net.stop.set()              # a refusal streak, a full disk, Stop or Ctrl+C: end the whole run
            raise
        finally:
            set_tag("")
            PROGRESS.item(num, remove=True)
            PROGRESS.step(add=1)
            PROGRESS.count(failed=len(failed))
            if finished:                # an item cut short stays in the marker, to be picked up next run
                with STATE_LOCK:
                    active.pop(it["assetId"], None)
                    mark()
            gate.release()

    pool = cf.ThreadPoolExecutor(max_workers=packs)
    futures = []
    try:
        for r in rows:
            it = r["item"]
            ue_work = bool(r["pv"]) and (args.verify or not r["done"])
            got = guarded(lambda: pending_files(cfg, net, state_dir, state, r, args.verify),
                          lambda text: failed.append((it.get("title"), text)))
            uid, files = got or (None, [])
            if not ue_work and not files:
                PROGRESS.step(add=1)
                continue
            while not net.stop.is_set() and not gate.acquire(timeout=0.5):
                pass
            if net.stop.is_set():
                break
            worked += 1
            PROGRESS.count(worked=worked)
            with STATE_LOCK:
                active[it["assetId"]] = {"assetId": it["assetId"], "title": it.get("title"),
                                         "started": time.strftime("%Y-%m-%d %H:%M:%S")}
                mark()
            futures.append(pool.submit(job, worked, r, uid, files, ue_work))
            if limit and worked >= limit:
                break
        fatal = None
        for fu in futures:
            try:
                fu.result()
            except Fatal as e:
                if fatal is None or str(fatal) == "stopped":
                    fatal = e
        if fatal:
            raise fatal
    except BaseException:
        net.stop.set()
        raise
    finally:
        pool.shutdown(wait=True)
    try:
        os.remove(lp(marker))
    except OSError:
        pass
    log()
    log("Done: %d items worked on, %d failures. %d requests, %s transferred, %s written to disk."
        % (worked, len(failed), net.requests, mb(net.downloaded), mb(written[0])))
    for t, e in failed:
        log("  failed: %s - %s" % (t, e))
    return 1 if failed else 0


def cmd_status(cfg, net, args):
    state = read_json(os.path.join(state_dir_of(cfg), "state.json"), {"assets": {}})
    recs = sorted(all_records(state), key=lambda r: (r.get("title") or "").lower())
    for r in recs:
        log("  %-16s %10s  %s  %s" % ("UE " + r["engineVersion"] if r.get("engineVersion") else r.get("format"), mb(r.get("bytes", 0)),
                                        r.get("completed") or r.get("downloaded"), r.get("title")))
    log("%d downloads, %s in %s" % (len(recs), mb(sum(r.get("bytes", 0) for r in recs)), cfg["output_dir"]))
    return 0


def build_parser():
    ap = argparse.ArgumentParser(description="Download the Unreal Engine content in your Fab library.")
    ap.add_argument("--config", help="use only this settings file (default: jamfabsync.ini next to the tool, "
                                     "then %%USERPROFILE%%\\.jamfabsync\\jamfabsync.ini)")
    sub = ap.add_subparsers(dest="command")
    sub.add_parser("interactive", help="open the JamFabSync window in your browser (the default with no command)")
    cf_ = sub.add_parser("config", help="edit the settings in your browser")
    cf_.add_argument("--defaults", action="store_true",
                     help="instead, print every setting with its default and what it means (an INI file)")
    sub.add_parser("login", help="sign in to an Epic account; run again to add another account")
    sub.add_parser("accounts", help="show which accounts are signed in")
    lo = sub.add_parser("logout", help="revoke and forget a stored sign-in")
    lo.add_argument("--account", help="the account to sign out (its display name)")
    lo.add_argument("--all", action="store_true", help="sign out every account")
    sub.add_parser("status", help="what is on disk")
    helps = {"list": "show the library and which version would be taken",
             "plan": "dry run: what a sync would download, with sizes",
             "sync": "download everything not yet complete",
             "refresh": "update fab.json of items already downloaded (account, license); downloads nothing"}
    for name in ("list", "plan", "sync", "refresh"):
        p = sub.add_parser(name, help=helps.get(name))
        p.add_argument("--cached", action="store_true", help="use the library listing saved by the last run")
        p.add_argument("--only", help="only items whose title contains this text (or an exact asset id)")
        p.add_argument("--account", help="only this signed-in account (its display name); default: all of them")
        p.add_argument("--category", action="append",
                       help="only items of this type or sub-category (exact name, e.g. Audio or \"Sound Effects\"); "
                            "may be repeated or comma-separated")
        p.add_argument("--selected", action="store_true",
                       help="only the items ticked in the checklist from plan --choose")
        if name == "plan":
            p.add_argument("--choose", action="store_true",
                           help="afterwards, open a checklist in the browser to pick which items to download")
        if name == "sync":
            p.add_argument("--limit", type=int, default=None,
                           help="stop after this many items (overrides max_items_per_run; 0 = no limit)")
            p.add_argument("--verify", action="store_true", help="re-check packs already marked complete")
            p.add_argument("--updates", action="store_true",
                           help="only packs with an update: a new build from the seller, or a version closer to yours")
            p.add_argument("--incomplete", action="store_true",
                           help="only items with downloads that were started and not finished")
        if name == "refresh":
            p.add_argument("--all", action="store_true",
                           help="look every item's store page up again, even ones already up to date")
    return ap


COMMANDS = {"login": cmd_login, "logout": cmd_logout, "accounts": cmd_accounts, "status": cmd_status,
            "list": cmd_list, "plan": cmd_plan, "refresh": cmd_refresh, "sync": cmd_sync}


def run_command(cfg, net, args):
    return COMMANDS[args.command](cfg, net, args) or 0


def main(argv=None):
    args = build_parser().parse_args(argv)
    if not args.command:
        args.command = "interactive"
    net = None
    try:
        if args.command == "interactive":
            return cmd_interactive(args)
        if args.command == "config":
            if args.defaults:
                sys.stdout.write(defaults_text())
                return 0
            return cmd_config(args)
        cfg = load_config(args.config)
        net = Net(cfg)
        return run_command(cfg, net, args)
    except (Fatal, ItemError, HttpError) as e:
        log("\n" + str(e))
        return 2
    except KeyboardInterrupt:
        if net:
            net.stop.set()
        log("\nInterrupted. Run sync again to carry on where it stopped; finished files and "
            "already-fetched data are kept.")
        return 130
