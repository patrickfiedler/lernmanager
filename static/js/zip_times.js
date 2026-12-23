// "Modified" time of every file in a zip, as UTC ISO strings, keyed by entry name.
// fflate's streaming Unzip does not hand out the extra field, so this reads the
// zip's table of contents (central directory) itself -- only that part of the
// file is loaded. NTFS extra field 0x000a (UTC) first, else the zip's own date
// (local time, converted with this computer's zone).
// Used by the copy check (grading-with-llm): when a file arrived in a folder.
async function zipFileTimes(file) {
    const tailStart = Math.max(0, file.size - 65557);
    const tail = new DataView(await file.slice(tailStart).arrayBuffer());
    let end = tail.byteLength - 22;
    while (end >= 0 && tail.getUint32(end, true) !== 0x06054b50) end--;
    if (end < 0) return {};
    let size = tail.getUint32(end + 12, true), offset = tail.getUint32(end + 16, true);
    if (offset === 0xffffffff || size === 0xffffffff) {   // zip64
        if (end < 20 || tail.getUint32(end - 20, true) !== 0x07064b50) return {};
        const at = Number(tail.getBigUint64(end - 12, true));
        const eocd = new DataView(await file.slice(at, at + 56).arrayBuffer());
        size = Number(eocd.getBigUint64(40, true));
        offset = Number(eocd.getBigUint64(48, true));
    }
    const dir = new DataView(await file.slice(offset, offset + size).arrayBuffer());
    const times = {};
    let p = 0;
    while (p + 46 <= dir.byteLength && dir.getUint32(p, true) === 0x02014b50) {
        const flags = dir.getUint16(p + 8, true);
        const nameLength = dir.getUint16(p + 28, true);
        const extraLength = dir.getUint16(p + 30, true);
        const commentLength = dir.getUint16(p + 32, true);
        const bytes = new Uint8Array(dir.buffer, p + 46, nameLength);
        // Same decoding as fflate, so the names match its entry names.
        const name = flags & 0x800 ? new TextDecoder().decode(bytes)
            : Array.from(bytes, b => String.fromCharCode(b)).join('');
        const at = ntfsModified(dir, p + 46 + nameLength, extraLength)
            || dosDate(dir.getUint16(p + 14, true), dir.getUint16(p + 12, true));
        if (at && !name.endsWith('/')) times[name] = at.toISOString().replace(/\.\d+Z$/, 'Z');
        p += 46 + nameLength + extraLength + commentLength;
    }
    return times;
}

function ntfsModified(view, start, length) {
    let p = start;
    while (p + 4 <= start + length) {
        const tag = view.getUint16(p, true), size = view.getUint16(p + 2, true);
        // 4 reserved bytes, then attribute 1: mtime, atime, ctime (100 ns since 1601)
        if (tag === 0x000a && size >= 16 && view.getUint16(p + 8, true) === 1) {
            const ticks = view.getBigUint64(p + 12, true);
            return ticks ? new Date(Number(ticks / 10000n - 11644473600000n)) : null;
        }
        p += 4 + size;
    }
    return null;
}

function dosDate(date, time) {
    if (!date) return null;
    return new Date(1980 + (date >> 9), ((date >> 5) & 15) - 1, date & 31,
                    time >> 11, (time >> 5) & 63, (time & 31) * 2);
}

if (typeof module !== 'undefined') module.exports = { zipFileTimes };
