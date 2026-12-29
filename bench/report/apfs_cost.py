"""Check a clone-aware inventory before using it in a host-space comparison."""

FIELDS = ("apfs_unique_bytes", "full_clone_bytes", "full_clone_count", "apfs_clone_tracking")


def host(row):
    raw = row["stat_allocated_bytes"]
    if type(raw) is not int or raw < 0:
        raise ValueError("invalid allocation")
    if not any(k in row for k in FIELDS):
        # Early timing runs predate the clone probe. Never pool those with new results.
        return raw
    if not all(k in row for k in FIELDS):
        raise ValueError("incomplete clone measurements")
    unique, shared, count, tracked = (row[k] for k in FIELDS)
    if (tracked is not True or not all(type(n) is int and n >= 0 for n in (unique, shared, count))
            or raw != unique + shared or bool(shared) != bool(count) or count > shared
            or (raw and not unique) or ("files" in row and count and count >= row["files"])):
        raise ValueError("invalid clone measurements")
    return unique


def check_split(item):
    if "native_allocation" in item or "apfs_unique_bytes" in item:
        native = item.get("native_allocation", {})
        if ("apfs_unique_bytes" not in native or item["native_bytes"] != host(native)
                or item["native_files"] != native["files"] or item["native_logical"] != native["logical_bytes"]):
            raise ValueError("incorrect allocation of the native binary")
