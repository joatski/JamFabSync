#!/usr/bin/python3
"""JamFabSync - download everything you own on Fab, politely.

    py jamfabsync.py                  the JamFabSync window in your browser (same as: interactive)
    py jamfabsync.py config           edit the settings in your browser
    py jamfabsync.py login            sign in (you log in at Epic, then paste a code); again to add an account
    py jamfabsync.py accounts         which accounts are signed in
    py jamfabsync.py list             show the library and which version would be taken
    py jamfabsync.py plan [--choose]  dry run with sizes; --choose picks items in a browser checklist
    py jamfabsync.py sync             download everything not yet complete (--selected: only the chosen)
    py jamfabsync.py refresh          update fab.json of items already downloaded; downloads nothing
    py jamfabsync.py status           what is on disk
    py jamfabsync.py logout           revoke and forget a stored sign-in

The code is in the jfs folder next to this file. See README.md.
"""
import sys

if sys.version_info < (3, 11):
    sys.exit("JamFabSync needs Python 3.11 or newer; this is Python %d.%d." % sys.version_info[:2])

from jfs.commands import main

if __name__ == "__main__":
    sys.exit(main())
