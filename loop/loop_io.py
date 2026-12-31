"""Local Loop state documents. Refuse links, aliases and duplicate keys."""
import hashlib
import json
import os
import stat
import uuid
from contextlib import ExitStack
from pathlib import Path


def document(path):
    return governance_json(audit_read(path))


def pairs(items):
    insist(len({k.casefold() for k, _ in items}) == len(items), "duplicate JSON key")
    return dict(items)


def audit_read(path, label="document"):
    path = Path(os.path.abspath(path))
    insist(path.name, label + ' missing')
    with ExitStack() as stack:
        fd = os.open(path.anchor, os.O_DIRECTORY | os.O_RDONLY)
        stack.callback(os.close, fd)
        for index, part in enumerate(path.parts[1:], start=1):
            directory = index < len(path.parts) - 1
            try:
                info = os.stat(part, dir_fd=fd, follow_symlinks=False)
                insist(not stat.S_ISLNK(info.st_mode) and (directory or info.st_nlink == 1),
                       label + " contains a link")
                insist(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode), label + " missing")
                flags = os.O_RDONLY | os.O_NOFOLLOW | (os.O_DIRECTORY if directory else os.O_NONBLOCK)
                fd = os.open(part, flags, dir_fd=fd)
            except (FileNotFoundError, NotADirectoryError):
                raise ValueError(label + " missing") from None
            stack.callback(os.close, fd)
            insist(os.path.samestat(info, os.fstat(fd)), label + " changed while reading")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read()
        after = os.fstat(fd)
        insist(after.st_ctime_ns == info.st_ctime_ns and after.st_size == len(data),
               label + " changed while reading")
        return data


def evidence_read(root, reference, label):
    insist(isinstance(reference, str) and reference.strip(), label + " missing")
    relative = reference.replace(chr(92), "/")
    parts = Path(relative).parts
    insist(parts and not relative.startswith("/") and ".." not in parts and
           not (len(relative) >= 3 and relative[0].isalpha() and relative[1:3] == ":/"),
           "Unsafe relative path: " + reference)
    return audit_read(root / relative, label)


def insist(condition, message):
    if not condition:
        raise ValueError(message)


def governance_json(raw):
    def invalid(token):
        raise ValueError("non-finite number: " + token)
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=pairs, parse_constant=invalid)


def parity_path(value):
    path = Path(os.path.abspath(value))
    insist(path.resolve() == path and path != path.parent, "Unsafe runtime path: " + str(path))
    return path


def ledger_encode(value):
    compact = False
    # Match the legacy report encoding, including escaped separators.
    from decimal import Decimal
    def number(v):
        if isinstance(v, float):
            if 1e16 <= abs(v) < 1e17:
                return format(Decimal(repr(v)), ".1f")
            return repr(v).replace("e", "E")
        return json.dumps(v, ensure_ascii=False, allow_nan=False)
    def encode(v, level):
        if not isinstance(v, (dict, list)):
            return number(v)
        insist(level < 64, "Excessive JSON nesting")
        sep = "" if compact else "\n" + "  " * level
        child = "" if compact else sep + "  "
        if isinstance(v, dict):
            left, right = "{", "}"
            items = [number(k) + (":" if compact else ": ") + encode(x, level + 1) for k, x in v.items()]
        else:
            left, right = "[", "]"
            items = [encode(x, level + 1) for x in v]
        return left + (child + ("," + child).join(items) + sep if items else "") + right
    raw = encode(value, 0)
    for char in ("\u0085", "\u2028", "\u2029"):
        raw = raw.replace(char, "\\u%04x" % ord(char))
    return (raw if compact else raw + "\n").encode()


def ledger_sync(folder):
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def ledger_write(path, raw):
    temp = path.with_name(".output-" + uuid.uuid4().hex + ".tmp")
    with temp.open("xb") as f:
        try:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
            os.link(temp, path, follow_symlinks=False)
        finally:
            temp.unlink(missing_ok=True)
    ledger_sync(path.parent)


def loop_save(path, value):
    data = ledger_encode(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    ledger_write(path, data)
    insist(audit_read(path) == data, "Loop output changed: " + str(path))
    return hashlib.sha256(data).hexdigest()
