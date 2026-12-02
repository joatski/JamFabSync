# JamFabSync

Download everything you own on [Fab](https://www.fab.com) to a folder you control, and keep it up to date.

- **Unreal Engine packs** at the engine version you choose (5.8 unless you set another). If a pack doesn't have that exact version, JamFabSync takes the newest one older than it.
- **Every other format** an item offers: FBX, glTF, OBJ, USD, Unity and so on.
- **One folder per item**, with a `fab.json` that records what the item is, which account owns it, its license, its tags and the seller's changelog, and what was downloaded.
- **Several Epic accounts** in one run, with no switching back and forth. An item owned by more than one account is downloaded once.
- **Safe to stop at any time.** Run it again and it carries on where it left off, resuming half-finished files.
- **Polite to Fab's servers.** Calls to Fab itself are spaced out, downloads run 16 at a time like the Fab plugin at its busiest, and the run stops after 3 refused requests in a row rather than pushing through.

JamFabSync is a personal tool. It is not made by, endorsed by or affiliated with Epic Games or Fab. It only downloads content your own accounts already own, using the same services the Epic Games Launcher and Fab plugin use. To do that it signs in with the Epic Games Launcher's public client id. Its requests identify themselves as JamFabSync; a setting switches that to the launcher's own identification, should Epic or Fab ever refuse JamFabSync. Downloaded content stays under the license you bought it with (see [Licenses](#licenses)).

## Requirements

- Windows, with [Python](https://www.python.org/downloads/) 3.11 or newer. No other packages are needed. `py` (the Python launcher that comes with Python for Windows) runs the newest Python you have installed; JamFabSync stops with a clear message if that is older than 3.11.
- Enough disk space. A plan tells you how much before anything is downloaded.

JamFabSync is only tested on Windows. On other systems sign-ins would be kept as plain files in your home folder rather than encrypted.

## Getting started

1. Double-click `JamFabSync.cmd`, or run JamFabSync with no command. This opens its window in your browser:

   ```powershell
   py jamfabsync.py
   ```

2. On the **Settings** tab (where the window opens when there are no settings yet), set the download folder, check the Unreal Engine version (5.8 by default; set yours if you use an older engine), and press Save.
3. On the **Home** tab, under "Add an account", open the Epic sign-in page and sign in there yourself; JamFabSync never sees your password. The page then shows a short block of text containing an `authorizationCode`. Paste it into the box and press Sign in.

   To add another account, sign out of Epic in that browser (or use a private window) and do step 3 again.

Then press **Plan and choose...** to see what there is to download, or **Download everything**.

Everything can also be done from the terminal (see [Using the terminal](#using-the-terminal)).

## The window

The window is a page in your browser, served by the terminal you started JamFabSync from. Keep that terminal open; closing it, or pressing **Quit** on the page, closes JamFabSync. You can also start it with `py jamfabsync.py interactive`.

![The JamFabSync window after a plan: the status bar, the library summary and actions, and the signed-in accounts](docs/window.png)

- **Home:**
  - How many of your library's items are downloaded, how much is on disk, and free space.
  - If any downloads were started and not finished, how many and how much partial data they hold, with a button that asks whether to **retry** them (download just those, carrying on where they stopped), **delete** the partial data, or cancel. Anything a running download is still working on is left out.
  - If Fab has updates for packs you have, how many, with a **Download updates** button (see [Updates](#updates)).
  - Buttons to plan and choose, download the chosen items, download everything, update `fab.json` files, and list the library or what's on disk.
  - Under "Only some items", options to work on one type or category, a title, or one account, or to reuse the last library listing.
  - Your signed-in accounts, with Sign out, and the place to add one.
- **Library:** everything in your libraries, downloaded or not. Not-yet-downloaded items have a faint grey background, and unfinished ones are tagged "Incomplete". For each item it shows what is on disk (the Unreal Engine version and other formats, with sizes and when they were downloaded), or for items not downloaded yet an estimated size (from sizes a plan looked up; "+" when part of it is not known yet) and which projects it was installed into (click one to open that folder in the project). The buttons on each row: a magnifying glass to show the item's folder in Explorer, **Install...** to put its Unreal Engine pack into one of your projects (see [Installing into a project](#installing-into-a-project)), **Download** for items not downloaded yet, and **Update** for packs tagged "Update available". Search, filter by Fab's categories, by downloaded or not, by having an update or being installed with an older build, and by account, and sort by name, newest first (account by account), category, size or download date. It shows your libraries as last read from Fab; it does not read them again.
- **Choose:** the checklist from "Plan and choose" (see [Choosing what to download](#choosing-what-to-download)). It opens by itself when a plan finishes.
- **Output:** everything JamFabSync prints, live.
- **Settings:** the settings page (see [Settings](#settings)).

One job runs at a time. While it runs, the header shows a **Stop** button (it stops after what is already in progress) and a status bar, on every tab, with:

- what it is doing (reading your library, looking up sizes, downloading, updating `fab.json` files) and how far along it is
- for downloads: items worked on, failures, how much has been written and transferred, the current speed and the time so far
- a small bar for each item being downloaded: its pack's chunks, or the file's bytes

## Choosing what to download

A plan looks up what is not downloaded yet and how big it is, then shows a checklist. Press **Plan and choose...** in the window, or run:

```powershell
py jamfabsync.py plan --choose
```

Each row of the checklist has a thumbnail, a link to the store page, the item's category, what would be downloaded and its size. You can search, sort (click a column heading; an arrow shows which one and which way), and tick items. The box at the top of the tick column ticks or unticks everything shown, and shows a dash when only some are ticked. A running total shows how much you've chosen and whether it fits on the drive, and a note at the bottom says how many items the search or filters are hiding. Sorting includes **Newest first (account by account)**: Fab doesn't give purchase dates, but it lists each library with the most recently added items first, and this follows that order. Orders from different accounts can't be compared, so with several accounts it goes through them one at a time; pick one in the account filter to see just that account.

The category filter follows Fab's own hierarchy: type › category › sub-category, for example 3D › Characters & Creatures › Humans. It shows how many items and how much space each branch holds, and picking a branch includes everything under it.

- **Save** keeps your choice. Download it later with **Download chosen** in the window, or `sync --selected`.
- **Download selected** saves your choice and starts downloading it straight away.

The first plan is slow: it makes a few requests per item to look up each pack's size (which means downloading its manifest, up to a few MB for big packs), each item's list of formats, and Fab's category list. Later plans reuse what was looked up for a week (see `formats_cache_days` under [Settings](#settings)), so they are much quicker.

## Updates

Sellers sometimes upload a new build of a pack (fixes, new assets) under the same engine version. Fab's library listing says which build it has now, and JamFabSync records the build it downloaded, so reading your library is enough to notice; no extra requests are made. A pack is also counted as updated when Fab gains a version closer to your engine version than the one you have.

- The **Library** tab tags such packs "Update available" and gives them an **Update** button; the **Home** tab says how many there are, with **Download updates** for all of them. In the terminal: `sync --updates`. A plain `sync` or **Download everything** includes them too.
- Updating brings the pack's folder in the download folder in line with the new build: only files that changed are fetched, and files the new build no longer has are removed from that folder. A new engine version goes into its own `UE_` folder next to the old one.
- Your projects are never changed by an update. A project that has an older build installed shows "older build: update..." next to "Installed in" on the Library tab; click it to check and install the new build there, with the usual list of what is replaced or removed and a warning for files you changed in the project since.

## Installing into a project

**Install...** on the Library tab copies a downloaded Unreal Engine pack into one of your Unreal Engine projects. Pick the project from the projects Unreal Engine remembers opening, with **Browse...**, or by typing a path: the `.uproject` file, the project folder, or any folder inside it (such as `Content`) all work. Then press **Check**; nothing is copied until you press **Install**.

Where things go:

- **Asset packs:** the pack's `Content` goes into the project's `Content`, keeping its folders exactly as they are. Unreal finds assets by their path, so they cannot be moved somewhere else.
- **Plugins:** into the project's `Plugins` folder, in a folder named after the plugin.
- **Complete projects** are not installed into other projects: open their `.uproject` from the item's folder instead.

The check shows how many files would be new, replaced, removed or are already there (with the lists), how much would be copied, and anything worth knowing first:

- **Engine versions:** a warning when the pack is for a newer engine than the project (assets saved in a newer engine cannot be opened by an older one), and for plugins when the versions differ at all (their code is built for one engine version).
- **Untidy packs:** a warning when the pack holds anything besides `Content` (only `Content` is installed; a `Config` folder may hold settings such as input mappings the pack expects), or puts more than one folder or loose files in `Content`, since such a pack can mix with or overwrite other packs' files. World Partition map data (`__ExternalActors__`, `__ExternalObjects__`) is expected for packs with maps and goes into the project's shared folders of the same name.
- **Installing again:** files the earlier install put there and the new version no longer has are removed; files the project or other packs put in the same folders are never touched. JamFabSync remembers a fingerprint (SHA-1) of every file it installed, so files you changed in the project since (for example edited and saved in the editor) are listed with a warning before an update would replace or remove them.
- **What stops it:** Unreal Editor having the project open, project files that another program is holding, not enough free space, or a download that is not finished.

The install itself runs like the other jobs, with its progress in the status bar.

## Using the terminal

Run these from the folder that holds `jamfabsync.py`:

```powershell
py jamfabsync.py plan               # what would be downloaded, and how much space it needs
py jamfabsync.py sync               # download everything not yet downloaded
py jamfabsync.py status             # what is on disk
```

`plan` downloads nothing. It lists every item and the version that would be taken, then shows:

- the size of the Unreal Engine packs and other formats still to download
- what is already on disk, and the free space left on the drive
- what's still missing, broken down by type and sub-category

### Narrowing a run

These work with `list`, `plan`, `sync` and `refresh`:

| Option | Effect |
|---|---|
| `--category NAME` | Only items of this type (e.g. `Audio`) or in this category or anything under it (e.g. `Environments`, `"Sound Effects"`). Repeat it, or separate names with commas. |
| `--only TEXT` | Only items whose title contains TEXT, or one exact asset id. |
| `--account NAME` | Only this signed-in account. By default all of them are used. |
| `--selected` | Only the items ticked in the checklist. |
| `--cached` | Reuse the library listing saved by the last run instead of reading it again. |

`sync` also takes:

- `--limit N`: stop after N items. Overrides the `max_items_per_run` setting for this run; `--limit 0` means no limit.
- `--verify`: re-check packs already marked complete.
- `--incomplete`: only items with downloads that were started and not finished.
- `--updates`: only packs with an update (see [Updates](#updates)).

### All commands

| Command | What it does |
|---|---|
| `interactive` | The JamFabSync window. Also what runs with no command. |
| `config` | Edit the settings in your browser. |
| `login` | Sign in to an Epic account by pasting the code into the terminal. Run it again to add another account. |
| `accounts` | Show which accounts are signed in. |
| `logout [--account NAME] [--all]` | Revoke a stored sign-in at Epic and delete it from this computer. |
| `list` | Show the library and which version would be taken. Quick: no size or format lookups. |
| `plan [--choose]` | Dry run with sizes; optionally pick items in a checklist. |
| `sync` | Download. |
| `refresh [--all]` | Update the `fab.json` of items already downloaded (account, license, tags, changelog), filling in whatever is missing. Downloads nothing. `--all` looks every item up again. |
| `status` | List what is on disk and the total size. |

Put `--config PATH` before the command to use only that settings file instead of the usual two (see [Settings](#settings)).

## What you get

```
<output_dir>/
  <title> [id]/
    fab.json            what the item is, its license, and what was downloaded
    UE_<version>/       the Unreal Engine pack (Content/ etc.), at the version taken
    fbx/, gltf/, ...    files of every other format
  .jamfabsync/          JamFabSync's own records (see below)
```

`fab.json` holds:

- the title, Fab link and ids, type and categories
- seller, description and images
- which of your accounts owns the item
- the engine versions the item offers
- each download, with its folder, version and size; for files in other formats also a fingerprint (SHA-1) and a history of every time it was downloaded, so a seller replacing a file's contents without changing anything else still shows (the download log notes it too)
- the item's license details (see [Licenses](#licenses))

`.jamfabsync/` holds what lets a run resume and avoid repeating work:

- download records
- saved library listings
- cached store-page data, format lists, pack sizes and Fab's category list
- your last checklist selection
- `staging/`: chunks of Unreal Engine packs that are still being put together

Leave `.jamfabsync/` in place. Without it, JamFabSync no longer knows what is complete and will check, and may download, everything again.

The one exception is `staging/`. Each pack's chunks are deleted once the pack is complete, so whatever is left belongs to packs that were interrupted; it is kept so they can resume without fetching those chunks again. It can grow to several GB. The window's Home tab lists these unfinished downloads and offers to retry or delete them.

## Licenses

Each `fab.json` has a `license` block built from the item's public Fab store page:

| Field | Meaning |
|---|---|
| `type` | `Fab Standard License`, `UE Marketplace License` (items from the old Unreal Engine Marketplace), `Creative Commons`, or `unknown`. An item offered under more than one gets them all, e.g. `Fab Standard License / Creative Commons`. |
| `termsUrl` | Where the terms are, when Fab gives a link. |
| `unrealEngineOnly` | `yes`: the store description says the item may only be used with Unreal Engine. `no`: the store page was read and says nothing of the kind. `likely`: an Epic Games item whose store page can no longer be read. `unknown`: anyone else's item whose store page can't be read. |
| `unrealEngineOnlyBasis` | Why `unrealEngineOnly` has that value. |
| `unrealEngineOnlyStatement` | The sentence from the store description, when there is one. |
| `aiTrainingForbidden` | The seller does not allow the item to be used for training AI. |
| `aiGenerated`, `mature` | Fab's flags for the item. |
| `source`, `checked` | Where the data came from (the store page, or why it wasn't available) and when it was checked. |

Two caveats:

- **This is a record, not legal advice.** Fab has no machine-readable "Unreal Engine only" flag, so `unrealEngineOnly` comes from the store description's own wording. When it matters, read the item's store page and the [Fab EULA](https://www.fab.com/eula).
- **Delisted items have no license data.** Items no longer on Fab have no store page to read. Their `fab.json` says so, but the files still download.

## Settings

The easy way to change settings is the settings page: the **Settings** tab of the window, or

```powershell
py jamfabsync.py config
```

It explains every setting and shows each one's default with a "use default" button. Settings are grouped as Downloads, Download filtering (formats and which versions to take), Network and Service addresses. Formats are picked with checkboxes, and "Identify as" shows the exact text requests are sent with. "Show advanced settings" reveals the rest, such as most network and service settings.

Settings are kept in INI files, read in this order (later ones win, setting by setting):

1. `jamfabsync.ini` next to `jamfabsync.py`. Optional; handy for settings shared by everyone using that copy of the tool.
2. `%USERPROFILE%\.jamfabsync\jamfabsync.ini`. Your own settings. The settings page writes here, and only the values that differ from what they would otherwise be.

To see every setting with its default and an explanation, as an INI file you could copy:

```powershell
py jamfabsync.py config --defaults
```

In these files, notes go on lines of their own (starting with `#`); a value can contain `#` or `;`, so a folder like `D:\Fab #1` works.

The main settings, in the `[general]` section:

| Setting | Default | Meaning |
|---|---|---|
| `output_dir` | (none) | Where everything goes. Must be set. |
| `target_engine_version` | `5.8` | The Unreal Engine version you want. Set this if you use an older engine. |
| `when_only_newer` | `skip` | For packs that only exist in newer versions: `skip` them, or take the `oldest`. |
| `formats` | `*` | Which formats to download: `*` for every format an item offers, or format codes separated by commas, e.g. `unreal-engine, fbx`. |
| `skip_formats` | `uefn` | Formats never to download, even when `formats` is `*`. |
| `formats_cache_days` | `7` | How long looked-up details are reused before being looked up again: store pages, format lists, pack sizes, and Fab's lists of categories and formats. |
| `max_items_per_run` | `0` | Stop each sync after this many items (0 = no limit). |
| `extra_listings` | (none) | Fab listing URLs or ids to include even if the library leaves them out. |

The `[network]` section controls speed and politeness:

| Setting | Default | Meaning |
|---|---|---|
| `max_in_flight` | `16` | Downloads running at once, over all items: the most the Fab plugin uses. This is how many requests are open at the same time, not a rate; how fast it goes depends on your connection. |
| `max_packs_at_once` | `2` | How many items are worked on at once. They share `max_in_flight`. |
| `max_requests_per_second` | `0` | Cap on all requests together; 0 = no cap. |
| `max_bytes_per_second` | `0` | Download speed cap; 0 = no cap. |
| `api_min_interval_seconds` | `0.5` | Gap between calls to fab.com itself (library, store pages, manifests). |
| `retries` | `6` | Retries per request for timeouts and server errors. |
| `backoff_base_seconds`, `backoff_max_seconds` | `2`, `120` | The wait before the first retry, which doubles each time up to the maximum. |
| `max_consecutive_refusals` | `3` | Stop the whole run after this many refusals (HTTP 403/429) in a row. |
| `timeout_seconds` | `60` | How long to wait on a silent connection. |
| `user_agent` | `jamfabsync` | How requests identify themselves: `jamfabsync` (as `JamFabSync/1.0`), `launcher` (as the Epic Games Launcher), or any other text, sent as it is. |

## Troubleshooting

| Message or situation | What it means and what to do |
|---|---|
| "Not signed in" | No Epic account is signed in. Add one on the Home tab, or run `login`. |
| A `fab.json` has `"tags": null` and its license says "store page hidden by Fab because the item is marked mature" | Fab does not show store pages of items marked mature to JamFabSync, so their tags, changelog and license details are not known. The download itself is not affected. |
| "The Fab service refused 3 requests in a row" (or "the download servers") | Fab is turning requests away, often because of too many in a short time. The run stops on purpose. Wait a while, then run it again; it carries on where it stopped. If it keeps happening, lower `max_in_flight`, set `max_requests_per_second`, or raise `api_min_interval_seconds`. If it starts happening on every run, Epic or Fab may have begun refusing JamFabSync by name: set "Identify as" (`user_agent`) to the Epic Games Launcher. |
| "Another JamFabSync sync is already running" | Only one `sync` or `refresh` can work on a download folder at a time. Wait for the other one to finish, or stop it. |
| "Unknown setting X in [section] of ..." | A settings file has a name JamFabSync doesn't know, usually a typo from editing it by hand. Fix or remove that line, or open the settings page and save. |
| "No saved library listing yet; run without --cached once" | "Reuse the library listing" needs one saved by an earlier run. Run once without it. |
| "could not read the listing's formats (HTTP ...)" | Fab would not give that item's list of other formats this time. Its Unreal Engine pack still downloads, and the other formats are tried again on the next run. (Items no longer on Fab are not an error: they simply have no other formats.) |
| A sync was stopped partway | Run it again. Items that were cut short are done first, and half-finished files are resumed. |
| The settings page says something is still needed | The download folder must be set, and at least one format chosen. Nothing can run until then. |

## Privacy and safety

- **Your Epic password** is only ever typed into Epic's own page in your browser.
- **Stored sign-ins** (refresh tokens) are kept in Windows Credential Manager, one entry per account named `JamFabSync:<account id>`. Windows encrypts them for your Windows user and keeps them on this computer only (they don't roam to other machines). Reading and writing them never shows a prompt. You can see or delete them in Control Panel → Credential Manager → Windows Credentials, or with `cmdkey /list:JamFabSync*`. `logout` revokes a sign-in at Epic and deletes its entry.
- **Who can read them:** like any per-user secret store, Credential Manager protects sign-ins from other Windows users and from someone with a copy of the disk. It does not protect them from programs running under your own login.
- **JamFabSync's pages** (the window, the checklist and the settings page) are served only to your own computer, at an address that changes every time, and refuse requests sent by other web pages.
- **Network access** goes only to Epic's and Fab's own services and download servers.
- **Refusals stop the run.** If Fab starts refusing requests, the run stops instead of retrying harder.

## Tests

```powershell
py -m unittest
```

This runs two sets of tests, both against fake local servers:

- `tests/test_offline.py` runs the whole tool in one ordered scenario against a fake Fab:
  - signing in with a code, multiple accounts, sign-in storage and sign-out
  - version choice, pack sizes, and plans with the checklist and category filter
  - parallel downloads, resuming after a crash, and resuming a pack that was cut off partway
  - license details and `refresh`
  - the settings files and the settings page
  - the window: its jobs (and refusing a second one), output, status bar, checklist, and a rejected sign-in code
- `tests/test_units.py` checks single pieces:
  - refused requests (a burst counts once; repeated refusals stop the run)
  - redirect loops, resuming a file the server answers wrongly
  - damaged manifests, unsafe paths, files with the same name, long paths on network drives
  - version choice including `when_only_newer = oldest`, extra listings
  - settings values with `#` and `;`, `config --defaults`, the user agent setting

It doesn't sign in to Epic for real or open pages in a browser. It ends with `OK`. It never contacts the real services and never touches your settings or your `JamFabSync:` sign-ins; it does create temporary `JamFabSyncTest-…` entries in Windows Credential Manager, and deletes them at the end.

## Files

| File | Purpose |
|---|---|
| `jamfabsync.py` | Start here: `py jamfabsync.py ...` |
| `JamFabSync.cmd` | Double-click to open the window. |
| `src/jamfabsync/` | The code, as a Python package. `commands.py` (the commands), `webui.py` (the window and pages), `download.py` (packs, chunks, files), `install.py` (installing packs into projects), `fab.py` (library, formats, licenses, the plan), `accounts.py` (sign-in), `settings.py`, `net.py` (paced HTTP), `core.py` (shared basics), `bps.py` (reads Unreal Engine pack manifests and chunks). |
| `src/jamfabsync/pages/` | The window, the checklist and the settings page, with the CSS and JavaScript they share. |
| `tests/` | The tests (see [Tests](#tests)). |
| `docs/window.png` | Screenshot of the window, used in this README. |

## License

MIT No Attribution (MIT-0): use, copy, change and share it freely, with no need to keep the copyright notice. See [LICENSE](LICENSE).

## Known issues and to-dos

- **Tags and changelogs can't be fetched for packs marked mature.** Fab hides the store page of a mature listing (it answers "Mature content hidden for user") from anyone not signed in to the fab.com website, and JamFabSync only has an Epic sign-in. For those packs, `fab.json` has `"tags": null` and `"changelog": null`, and the license says it is mature and that its store page was hidden, with the Unreal Engine only and AI training fields unknown. The packs themselves download normally. A possible fix is a browser button that, while you are signed in to fab.com, reads these store pages and hands them to JamFabSync.
