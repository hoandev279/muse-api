// Trình tạo ZIP tối giản (phương thức STORE — không nén, phù hợp cho JSON văn bản).
// Tự viết để extension không phải kèm thư viện bên ngoài (JSZip ~100KB).
// Đủ chuẩn ZIP 2.0: local header + central directory + EOCD, cờ UTF-8 cho tên file.

const CRC_TABLE = new Uint32Array(256);
for (let n = 0; n < 256; n += 1) {
  let c = n;
  for (let k = 0; k < 8; k += 1) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
  CRC_TABLE[n] = c >>> 0;
}

function crc32(bytes) {
  let crc = -1;
  for (let i = 0; i < bytes.length; i += 1) {
    crc = (crc >>> 8) ^ CRC_TABLE[(crc ^ bytes[i]) & 0xff];
  }
  return (crc ^ -1) >>> 0;
}

// ZIP lưu thời gian theo định dạng DOS (giờ địa phương).
function dosDateTime(date) {
  const time =
    ((date.getHours() & 0x1f) << 11) |
    ((date.getMinutes() & 0x3f) << 5) |
    ((date.getSeconds() >> 1) & 0x1f);
  const day =
    (((date.getFullYear() - 1980) & 0x7f) << 9) |
    (((date.getMonth() + 1) & 0x0f) << 5) |
    (date.getDate() & 0x1f);
  return { time, day };
}

const encoder = new TextEncoder();

function toBytes(value) {
  return typeof value === 'string' ? encoder.encode(value) : value;
}

/**
 * Tạo file ZIP từ danh sách entry.
 * @param {Array<{name: string, content: string|Uint8Array, date?: Date}>} entries
 * @returns {Blob} Blob 'application/zip' sẵn sàng để tải xuống.
 */
export function createZip(entries) {
  if (entries.length > 65535) throw new Error('Quá nhiều file trong ZIP');

  const parts = [];
  const centralParts = [];
  let offset = 0;
  const now = new Date();

  for (const entry of entries) {
    const nameBytes = encoder.encode(entry.name);
    const data = toBytes(entry.content);
    const crc = crc32(data);
    const { time, day } = dosDateTime(entry.date ?? now);

    // Local file header (30 byte) + tên + dữ liệu.
    const local = new DataView(new ArrayBuffer(30));
    local.setUint32(0, 0x04034b50, true); // signature
    local.setUint16(4, 20, true); // version cần để giải nén
    local.setUint16(6, 0x0800, true); // cờ: tên file UTF-8
    local.setUint16(8, 0, true); // phương thức: STORE
    local.setUint16(10, time, true);
    local.setUint16(12, day, true);
    local.setUint32(14, crc, true);
    local.setUint32(18, data.length, true); // kích thước đã nén
    local.setUint32(22, data.length, true); // kích thước gốc
    local.setUint16(26, nameBytes.length, true);
    local.setUint16(28, 0, true); // độ dài extra field

    parts.push(new Uint8Array(local.buffer), nameBytes, data);

    // Central directory header (46 byte) — ghi sau, nhưng trỏ về offset local header.
    const dir = new DataView(new ArrayBuffer(46));
    dir.setUint32(0, 0x02014b50, true);
    dir.setUint16(4, 20, true); // version tạo bởi
    dir.setUint16(6, 20, true);
    dir.setUint16(8, 0x0800, true);
    dir.setUint16(10, 0, true);
    dir.setUint16(12, time, true);
    dir.setUint16(14, day, true);
    dir.setUint32(16, crc, true);
    dir.setUint32(20, data.length, true);
    dir.setUint32(24, data.length, true);
    dir.setUint16(28, nameBytes.length, true);
    dir.setUint16(30, 0, true); // extra
    dir.setUint16(32, 0, true); // comment
    dir.setUint16(34, 0, true); // số đĩa bắt đầu
    dir.setUint16(36, 0, true); // thuộc tính trong
    dir.setUint32(38, 0, true); // thuộc tính ngoài
    dir.setUint32(42, offset, true); // vị trí local header

    centralParts.push(new Uint8Array(dir.buffer), nameBytes);
    offset += 30 + nameBytes.length + data.length;
  }

  const centralSize = centralParts.reduce((sum, part) => sum + part.length, 0);

  // End of central directory (22 byte).
  const eocd = new DataView(new ArrayBuffer(22));
  eocd.setUint32(0, 0x06054b50, true);
  eocd.setUint16(4, 0, true); // số đĩa
  eocd.setUint16(6, 0, true); // đĩa bắt đầu central dir
  eocd.setUint16(8, entries.length, true); // số entry trên đĩa này
  eocd.setUint16(10, entries.length, true); // tổng số entry
  eocd.setUint32(12, centralSize, true);
  eocd.setUint32(16, offset, true); // vị trí central directory
  eocd.setUint16(20, 0, true); // độ dài comment

  return new Blob([...parts, ...centralParts, new Uint8Array(eocd.buffer)], {
    type: 'application/zip'
  });
}
