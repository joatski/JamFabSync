"""Readers for Epic BuildPatchServices manifests and chunk files.

Layouts follow the engine source (Runtime/Online/BuildPatchServices):
  Private/Data/ManifestData.cpp   binary manifest
  Private/BuildPatchManifest.cpp  legacy JSON manifest
  Private/Data/ChunkData.cpp      chunk file header
  Private/BuildPatchUtil.cpp      chunk file names
"""
import base64
import hashlib
import json
import struct
import zlib
from dataclasses import dataclass, field

MANIFEST_MAGIC = 0x44BEC00C
CHUNK_MAGIC = 0xB1FE3AA2

# EFeatureLevel values that change how data is read or located.
FL_DATA_FILE_RENAMES = 3
FL_CHUNKS_STORED_BY_SECRET = 23

ZERO_GUID = (0, 0, 0, 0)


class FormatError(Exception):
    pass


@dataclass
class Chunk:
    guid: tuple
    hash: int = 0            # rolling hash, part of the file name
    sha1: bytes = b""       # sha1 of the uncompressed chunk data (may be all zero)
    group: int = 0
    window_size: int = 1024 * 1024
    file_size: int = 0       # size of the .chunk file on the CDN
    secret_id: tuple = ZERO_GUID


@dataclass
class FilePart:
    guid: tuple
    offset: int
    size: int


@dataclass
class FileEntry:
    name: str
    sha1: bytes
    parts: list = field(default_factory=list)
    symlink: str = ""
    flags: int = 0

    @property
    def size(self):
        return sum(p.size for p in self.parts)


@dataclass
class Manifest:
    feature_level: int = 0
    is_file_data: bool = False
    app_name: str = ""
    build_version: str = ""
    chunks: dict = field(default_factory=dict)   # guid -> Chunk
    files: list = field(default_factory=list)
    custom: dict = field(default_factory=dict)

    @property
    def total_size(self):
        return sum(f.size for f in self.files)


def guid_str(g):
    return "%08X%08X%08X%08X" % g


def guid_bytes(g):
    return struct.pack("<4I", *g)


def _mini(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def chunk_subdir(level):
    if level < FL_DATA_FILE_RENAMES:
        return "Chunks"
    if level < 6:
        return "ChunksV2"
    if level < 15:
        return "ChunksV3"
    if level < 22:
        return "ChunksV4"
    return "ChunksV5"


def chunk_path(level, c):
    """Path of a chunk below a distribution base URL."""
    crc_group = (zlib.crc32(guid_bytes(c.guid)) & 0xFFFFFFFF) % 100
    if level < FL_DATA_FILE_RENAMES:
        return "Chunks/%02d/%s.chunk" % (crc_group, guid_str(c.guid))
    if level < FL_CHUNKS_STORED_BY_SECRET:
        return "%s/%02d/%016X_%s.chunk" % (chunk_subdir(level), c.group, c.hash, guid_str(c.guid))
    secret = "plain" if c.secret_id == ZERO_GUID else _mini(guid_bytes(c.secret_id))
    return "%s/%s/%02d/%s_%s.chunk" % (
        chunk_subdir(level), secret, crc_group,
        _mini(struct.pack("<Q", c.hash)), _mini(guid_bytes(c.guid)))


# --------------------------------------------------------------------------
# binary reader

class _Reader:
    def __init__(self, data, pos=0):
        self.d = data
        self.p = pos

    def take(self, n):
        if n < 0 or self.p + n > len(self.d):
            raise FormatError("unexpected end of data")
        b = self.d[self.p:self.p + n]
        self.p += n
        return b

    def unpack(self, fmt):
        return struct.unpack("<" + fmt, self.take(struct.calcsize("<" + fmt)))

    def u8(self):
        return self.take(1)[0]

    def u32(self):
        return self.unpack("I")[0]

    def i32(self):
        return self.unpack("i")[0]

    def guid(self):
        return self.unpack("4I")

    def fstring(self):
        n = self.i32()
        if n == 0:
            return ""
        if n < 0:
            return self.take(-n * 2).decode("utf-16-le").rstrip("\0")
        return self.take(n).decode("latin-1").rstrip("\0")

    def fstring_array(self):
        return [self.fstring() for _ in range(self.i32())]


def parse_manifest(data):
    if len(data) >= 4 and struct.unpack_from("<I", data)[0] == MANIFEST_MAGIC:
        return _parse_binary(data)
    head = data.lstrip()[:1]
    if head == b"{":
        return _parse_json(data)
    raise FormatError("not a BuildPatchServices manifest")


def _parse_binary(data):
    r = _Reader(data)
    _magic, header_size, size_raw, size_stored = r.unpack("4I")
    sha = r.take(20)
    stored_as = r.u8()
    if stored_as & 0x02:
        raise FormatError("manifest is encrypted")
    body = data[header_size:header_size + size_stored]
    if stored_as & 0x01:
        body = zlib.decompress(body)
    if len(body) != size_raw:
        raise FormatError("manifest body size mismatch")
    if hashlib.sha1(body).digest() != sha:
        raise FormatError("manifest body hash mismatch")

    m = Manifest()
    r = _Reader(body)

    # meta
    start = r.p
    size = r.u32()
    _ver = r.u8()
    m.feature_level = r.i32()
    m.is_file_data = r.u8() != 0
    _app_id = r.u32()
    m.app_name = r.fstring()
    m.build_version = r.fstring()
    r.p = start + size

    # chunk list (stored column by column)
    start = r.p
    size = r.u32()
    ver = r.u8()
    n = r.i32()
    chunks = [Chunk(guid=r.guid()) for _ in range(n)]
    for c in chunks:
        c.hash = r.unpack("Q")[0]
    for c in chunks:
        c.sha1 = r.take(20)
    for c in chunks:
        c.group = r.u8()
    for c in chunks:
        c.window_size = r.u32()
    for c in chunks:
        c.file_size = r.unpack("q")[0]
    if ver >= 1:
        for c in chunks:
            c.secret_id = r.guid()
    r.p = start + size
    m.chunks = {c.guid: c for c in chunks}

    # file list (stored column by column)
    start = r.p
    size = r.u32()
    _ver = r.u8()
    n = r.i32()
    files = [FileEntry(name=r.fstring(), sha1=b"") for _ in range(n)]
    for f in files:
        f.symlink = r.fstring()
    for f in files:
        f.sha1 = r.take(20)
    for f in files:
        f.flags = r.u8()
    for f in files:
        r.fstring_array()          # install tags
    for f in files:
        for _ in range(r.i32()):
            pstart = r.p
            psize = r.u32()
            g = r.guid()
            off, sz = r.unpack("2I")
            f.parts.append(FilePart(g, off, sz))
            r.p = pstart + psize
    r.p = start + size
    m.files = files

    # custom fields
    if r.p < len(body):
        start = r.p
        size = r.u32()
        _ver = r.u8()
        n = r.i32()
        keys = [r.fstring() for _ in range(n)]
        vals = [r.fstring() for _ in range(n)]
        m.custom = dict(zip(keys, vals))
    return m


def _blob(s, nbytes):
    """FString::ToBlob: every byte is three decimal digits; little-endian value."""
    raw = bytes(int(s[i:i + 3]) for i in range(0, len(s), 3))
    return int.from_bytes(raw[:nbytes], "little")


def _blob_bytes(s):
    return bytes(int(s[i:i + 3]) for i in range(0, len(s), 3))


def _guid_from_hex(s):
    s = s.replace("-", "")
    if len(s) != 32:
        raise FormatError("bad guid %r" % s)
    return tuple(int(s[i:i + 8], 16) for i in range(0, 32, 8))


def _parse_json(data):
    j = json.loads(data.decode("utf-8-sig"))
    m = Manifest()
    m.feature_level = _blob(j.get("ManifestFileVersion", "000000000000"), 4)
    m.is_file_data = bool(j.get("bIsFileData", False))
    m.app_name = j.get("AppNameString", "")
    m.build_version = j.get("BuildVersionString", "")
    for jf in j.get("FileManifestList", []):
        f = FileEntry(name=jf["Filename"], sha1=_blob_bytes(jf["FileHash"]),
                      symlink=jf.get("SymlinkTarget", ""))
        for jp in jf.get("FileChunkParts", []):
            g = _guid_from_hex(jp["Guid"])
            f.parts.append(FilePart(g, _blob(jp["Offset"], 4), _blob(jp["Size"], 4)))
            m.chunks.setdefault(g, Chunk(guid=g))
        m.files.append(f)
    for k, v in j.get("ChunkHashList", {}).items():
        g = _guid_from_hex(k)
        if g in m.chunks:
            m.chunks[g].hash = _blob(v, 8)
    for k, v in j.get("ChunkShaList", {}).items():
        g = _guid_from_hex(k)
        if g in m.chunks:
            m.chunks[g].sha1 = bytes.fromhex(v)
    for k, v in j.get("DataGroupList", {}).items():
        g = _guid_from_hex(k)
        if g in m.chunks:
            m.chunks[g].group = _blob(v, 1)
    for k, v in j.get("ChunkFilesizeList", {}).items():
        g = _guid_from_hex(k)
        if g in m.chunks:
            m.chunks[g].file_size = _blob(v, 8)
    m.custom = dict(j.get("CustomFields", {}))
    return m


def decode_chunk(data, expect=None):
    """Return the uncompressed payload of a .chunk file, verified where possible."""
    r = _Reader(data)
    magic, version, header_size, stored_size = r.unpack("4I")
    if magic != CHUNK_MAGIC:
        raise FormatError("not a chunk file")
    guid = r.guid()
    _rolling = r.unpack("Q")[0]
    stored_as = r.u8()
    sha, hash_type = b"", 0x01
    if version >= 2:
        sha = r.take(20)
        hash_type = r.u8()
    if stored_as & 0x02:
        raise FormatError("chunk is encrypted")
    payload = data[header_size:header_size + stored_size]
    if len(payload) != stored_size:
        raise FormatError("chunk is truncated")
    if stored_as & 0x01:
        try:
            payload = zlib.decompress(payload)
        except zlib.error as e:
            raise FormatError("chunk does not decompress: %s" % e)
    if expect is not None and guid != expect.guid:
        raise FormatError("chunk guid does not match the manifest")
    digest = None
    if hash_type & 0x02:
        digest = hashlib.sha1(payload).digest()
        if digest != sha:
            raise FormatError("chunk data hash mismatch")
    if expect is not None and expect.sha1 and any(expect.sha1):
        digest = digest or hashlib.sha1(payload).digest()
        if digest != expect.sha1:
            raise FormatError("chunk data does not match the manifest hash")
    return payload
