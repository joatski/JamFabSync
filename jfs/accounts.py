"""Epic sign-in: stored sign-ins (Windows Credential Manager) and the session that uses them."""
import base64
import json
import os
import re
import threading
import time
import urllib.parse

from .core import CLIENT_ID, CLIENT_SECRET, CMD, Fatal, HttpError, ItemError, log, safe_id
from .settings import user_settings_path


# Windows Credential Manager: one "generic" credential per account, named <prefix>:<account id>, kept on
# this computer only (not roamed). Windows encrypts it for the signed-in Windows user. Unlike files in
# AppData it is not redirected for packaged apps, so every program run as this user sees the same entries.
CRED_TYPE_GENERIC = 1


CRED_PERSIST_LOCAL_MACHINE = 2


ERROR_NOT_FOUND = 1168


_vault = {}


def vault_prefix():
    return os.environ.get("JAMFABSYNC_VAULT") or "JamFabSync"


def use_vault():
    return os.name == "nt"


def _vault_api():
    if _vault:
        return _vault
    import ctypes
    from ctypes import wintypes

    class FILETIME(ctypes.Structure):
        _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

    class CRED(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                    ("Comment", wintypes.LPWSTR), ("LastWritten", FILETIME),
                    ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                    ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
                    ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
                    ("UserName", wintypes.LPWSTR)]

    a = ctypes.WinDLL("advapi32", use_last_error=True)
    a.CredWriteW.argtypes = [ctypes.POINTER(CRED), wintypes.DWORD]
    a.CredWriteW.restype = wintypes.BOOL
    a.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                            ctypes.POINTER(ctypes.POINTER(CRED))]
    a.CredReadW.restype = wintypes.BOOL
    a.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    a.CredDeleteW.restype = wintypes.BOOL
    a.CredEnumerateW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                 ctypes.POINTER(ctypes.POINTER(ctypes.POINTER(CRED)))]
    a.CredEnumerateW.restype = wintypes.BOOL
    a.CredFree.argtypes = [ctypes.c_void_p]
    a.CredFree.restype = None
    _vault.update(ctypes=ctypes, wintypes=wintypes, CRED=CRED, a=a)
    return _vault


def _vault_fail(what):
    v = _vault_api()
    err = v["ctypes"].get_last_error()
    raise Fatal("Windows Credential Manager refused to %s (%s)." % (what, v["ctypes"].FormatError(err).strip()))


def _vault_entry(c):
    v = _vault_api()
    raw = v["ctypes"].string_at(c.CredentialBlob, c.CredentialBlobSize)
    written = ((c.LastWritten.hi << 32) | c.LastWritten.lo) / 1e7 - 11644473600
    try:
        tok = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    return (tok, written) if isinstance(tok, dict) and tok.get("account_id") else None


def vault_read(account_id):
    """(stored sign-in, when it was written) or None."""
    v = _vault_api()
    ptr = v["ctypes"].POINTER(v["CRED"])()
    if not v["a"].CredReadW("%s:%s" % (vault_prefix(), account_id), CRED_TYPE_GENERIC, 0, v["ctypes"].byref(ptr)):
        if v["ctypes"].get_last_error() == ERROR_NOT_FOUND:
            return None
        _vault_fail("read a stored sign-in")
    try:
        return _vault_entry(ptr.contents)
    finally:
        v["a"].CredFree(ptr)


def vault_write(keep):
    v = _vault_api()
    ctypes = v["ctypes"]
    raw = json.dumps(keep).encode("utf-8")
    if len(raw) > 2560:                 # CRED_MAX_CREDENTIAL_BLOB_SIZE
        raise Fatal("This sign-in is too large to keep in Windows Credential Manager (%d bytes; at most 2560)."
                    % len(raw))
    blob = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
    c = v["CRED"]()
    c.Type = CRED_TYPE_GENERIC
    c.TargetName = "%s:%s" % (vault_prefix(), keep["account_id"])
    c.Comment = "JamFabSync: Epic sign-in used to download your Fab library"
    c.CredentialBlobSize = len(raw)
    c.CredentialBlob = ctypes.cast(blob, ctypes.POINTER(ctypes.c_ubyte))
    c.Persist = CRED_PERSIST_LOCAL_MACHINE
    c.UserName = keep.get("displayName") or keep["account_id"]
    if not v["a"].CredWriteW(ctypes.byref(c), 0):
        _vault_fail("store the sign-in")


def vault_delete(account_id):
    v = _vault_api()
    if not v["a"].CredDeleteW("%s:%s" % (vault_prefix(), account_id), CRED_TYPE_GENERIC, 0):
        if v["ctypes"].get_last_error() != ERROR_NOT_FOUND:
            _vault_fail("remove the stored sign-in")


def vault_list():
    v = _vault_api()
    ctypes = v["ctypes"]
    n = v["wintypes"].DWORD()
    arr = ctypes.POINTER(ctypes.POINTER(v["CRED"]))()
    if not v["a"].CredEnumerateW(vault_prefix() + ":*", 0, ctypes.byref(n), ctypes.byref(arr)):
        if ctypes.get_last_error() == ERROR_NOT_FOUND:
            return []
        _vault_fail("list the stored sign-ins")
    try:
        out = []
        for i in range(n.value):
            c = arr[i].contents
            if c.Type == CRED_TYPE_GENERIC:
                e = _vault_entry(c)
                if e:
                    out.append(e[0])
        return out
    finally:
        v["a"].CredFree(arr)


def accounts_dir():
    """Where sign-ins are kept as files when Windows Credential Manager is not available."""
    return os.path.join(os.path.dirname(user_settings_path()), "accounts")


def read_token_file(path):
    try:
        with open(path, "rb") as f:
            return json.loads(f.read())
    except FileNotFoundError:
        return None


def write_token_file(path, keep):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(keep, f)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def list_accounts():
    """Stored sign-ins, oldest first. Each is {refresh_token, account_id, displayName, added}."""
    if use_vault():
        out = vault_list()
    else:
        folder = accounts_dir()
        names = sorted(os.listdir(folder)) if os.path.isdir(folder) else []
        out = [t for t in (read_token_file(os.path.join(folder, n)) for n in names if n.endswith(".json"))
               if t and t.get("account_id")]
    return sorted(out, key=lambda t: (t.get("added") or 0, t["account_id"]))


def token_path(account_id):
    """The sign-in file of an account (used when Windows Credential Manager is not available)."""
    return os.path.join(accounts_dir(), safe_id(account_id) + ".json")


def token_where(account_id):
    """Where an account's sign-in is kept, in words."""
    if use_vault():
        return "Windows Credential Manager, entry %s:%s" % (vault_prefix(), account_id)
    return token_path(account_id)


def save_token(tok):
    keep = {k: tok.get(k) for k in ("refresh_token", "account_id", "displayName")}
    old = load_token(tok["account_id"]) or {}
    keep["added"] = old.get("added", time.time())
    if not keep.get("displayName"):
        keep["displayName"] = old.get("displayName")
    if use_vault():
        vault_write(keep)
    else:
        write_token_file(token_path(tok["account_id"]), keep)


def load_token(account_id=None):
    if account_id is None:
        accts = list_accounts()
        return accts[0] if accts else None
    if use_vault():
        got = vault_read(account_id)
        return got[0] if got else None
    return read_token_file(token_path(account_id))


def delete_token(account_id):
    if use_vault():
        vault_delete(account_id)
    elif os.path.exists(token_path(account_id)):
        os.remove(token_path(account_id))


def account_label(tok):
    return tok.get("displayName") or tok["account_id"]


def pick_accounts(wanted=None):
    """The stored sign-ins to use: all of them, or the one named."""
    accts = list_accounts()
    if not accts:
        raise Fatal("Not signed in. Run: " + CMD + " login")
    if not wanted:
        return accts
    hit = [a for a in accts if wanted.lower() in ((a.get("displayName") or "").lower(), a["account_id"].lower())]
    if not hit:
        raise Fatal("No signed-in account is called %r. Signed in: %s"
                    % (wanted, ", ".join(account_label(a) for a in accts)))
    return hit


class Session:
    def __init__(self, cfg, net, account=None):
        self.cfg = cfg
        self.net = net
        self.access = None
        self.expires = 0
        self.account_id = account["account_id"] if account else None
        self.name = account.get("displayName") if account else None
        self.lock = threading.Lock()

    def _token_call(self, fields):
        basic = base64.b64encode(("%s:%s" % (CLIENT_ID, CLIENT_SECRET)).encode()).decode()
        fields = dict(fields, token_type="eg1")
        who = " for " + self.label if self.account_id else ""
        try:
            _, _, data = self.net.request(
                "POST", self.cfg["endpoints"]["account"] + "/account/api/oauth/token",
                {"Authorization": "basic " + basic, "Content-Type": "application/x-www-form-urlencoded"},
                urllib.parse.urlencode(fields).encode(), kind="api",
                retries=0 if fields["grant_type"] == "authorization_code" else None)   # a code works only once
        except HttpError as e:
            if e.status >= 500 or e.status == 429:
                raise Fatal("Epic's sign-in service is not answering properly right now (HTTP %s). "
                            "Try again later." % e.status)
            detail = ""
            try:
                detail = json.loads(e.body).get("errorMessage", "")
            except Exception:
                pass
            raise Fatal("Sign-in%s was not accepted (HTTP %s). %s\nRun: %s login" % (who, e.status, detail, CMD))
        except ItemError as e:
            raise Fatal("Could not reach Epic's sign-in service (%s). Check the connection and try again." % e)
        try:
            tok = json.loads(data)
            tok["access_token"], tok["account_id"]
        except (ValueError, KeyError, TypeError):
            raise Fatal("Epic's sign-in service sent a reply JamFabSync does not understand. Try again later.")
        self.access = tok["access_token"]
        self.expires = time.time() + float(tok.get("expires_in", 3600))
        if self.account_id and tok["account_id"] != self.account_id:
            raise Fatal("Epic answered for a different account than the one stored; sign in again.")
        self.account_id = tok["account_id"]
        self.name = tok.get("displayName") or self.name
        save_token(tok)
        return tok

    @property
    def label(self):
        return self.name or self.account_id or "?"

    def login_with_code(self, code):
        return self._token_call({"grant_type": "authorization_code", "code": code})

    def ensure(self, force=False):
        with self.lock:
            if self.access and not force and time.time() < self.expires - 300:
                return
            stored = load_token(self.account_id)
            if not stored or not stored.get("refresh_token"):
                raise Fatal("Not signed in. Run: " + CMD + " login")
            self._token_call({"grant_type": "refresh_token", "refresh_token": stored["refresh_token"]})

    def call(self, method, url, body=None):
        """A signed call to fab.com; returns parsed JSON."""
        for attempt in (0, 1):
            self.ensure(force=attempt == 1)
            headers = {"Authorization": "bearer " + self.access, "Accept": "application/json"}
            payload = None
            if body is not None:
                headers["Content-Type"] = "application/json"
                payload = json.dumps(body).encode()
            try:
                _, _, data = self.net.request(method, url, headers, payload, kind="api")
            except HttpError as e:
                if e.status == 401 and attempt == 0:
                    continue
                raise
            try:
                return json.loads(data)
            except ValueError:
                raise ItemError("unexpected reply from %s (not JSON)" % url.split("?")[0])

    def logout(self):
        stored = load_token(self.account_id)
        if not stored:
            log("Not signed in.")
            return
        try:
            self.ensure()
            self.net.request("DELETE", self.cfg["endpoints"]["account"]
                             + "/account/api/oauth/sessions/kill/" + self.access,
                             {"Authorization": "bearer " + self.access}, kind="api")
            log("Sign-in revoked at Epic.")
        except (Fatal, HttpError, ItemError) as e:
            log("Could not revoke at Epic (%s); removing the local copy anyway." % e)
        delete_token(self.account_id)
        log("Stored sign-in for %s removed." % self.label)


def login_with_pasted(cfg, net, pasted):
    """Sign in with the authorizationCode (or the whole text of the page that shows it)."""
    pasted = pasted.strip()
    m = re.search(r'"authorizationCode"\s*:\s*"([0-9a-fA-F]+)"', pasted)
    code = m.group(1) if m else pasted.strip('"')
    if not re.fullmatch(r"[0-9a-fA-F]{16,64}", code):
        raise Fatal("That does not look like an authorization code.")
    sess = Session(cfg, net)
    sess.login_with_code(code)
    log("Signed in as %s. The sign-in is stored encrypted for this Windows user in %s"
        % (sess.label, token_where(sess.account_id)))
    accts = list_accounts()
    if len(accts) > 1:
        log("%d accounts are signed in now (%s); list, plan and sync cover all of them."
            % (len(accts), ", ".join(account_label(a) for a in accts)))
    else:
        log("To add another account, sign out of Epic in the browser (or use a private window) "
            "and run login again.")
