import CryptoKit
import Darwin
import Foundation

// Index the contents of a regular file by its identity and high-resolution
// metadata. Renames, chmod, in-place rewrites with a restored mtime, and
// checkout replacements invalidate entries. Links are always read directly.
struct FileStamp: Hashable {
  let device: UInt64
  let inode: UInt64
  let size: Int64
  let permissions: UInt64
  let birth: Int64
  let changed: Int64
  let modified: Int64
  init(_ s: stat) {
    device = UInt64(UInt32(bitPattern: s.st_dev))
    inode = s.st_ino
    size = s.st_size
    permissions = UInt64(s.st_mode)
    func nanos(_ t: timespec) -> Int64 {
      Int64(t.tv_sec) &* 1_000_000_000 &+ Int64(t.tv_nsec)
    }
    birth = nanos(s.st_birthtimespec)
    changed = nanos(s.st_ctimespec)
    modified = nanos(s.st_mtimespec)
  }
  var cacheable: Bool {
    inode != 0 && changed % 1_000_000_000 != 0 && birth != 0
  }
}

// The index contains fixed-size, integer-only records and no paths. It is a
// disposable optimization. Never trust truncated, foreign or damaged records.
private struct IndexedFile {
  let stamp: FileStamp
  let a: UInt64
  let b: UInt64
  let c: UInt64
  let d: UInt64

  init(stamp: FileStamp, hash: String) {
    self.stamp = stamp
    let bytes = Array(hash.utf8)
    precondition(bytes.count == 64)
    func word(_ start: Int) -> UInt64 {
      bytes[start..<start + 16].reduce(UInt64(0)) { result, n in
        (result << 4) | UInt64(n > 57 ? n - 87 : n - 48)
      }
    }
    a = word(0)
    b = word(16)
    c = word(32)
    d = word(48)
  }
  var hash: String {
    let symbols = Array("0123456789abcdef".utf8)
    var bytes = [UInt8]()
    bytes.reserveCapacity(64)
    for n in [a, b, c, d] {
      for j in stride(from: 60, through: 0, by: -4) {
        bytes.append(symbols[Int((n >> j) & 15)])
      }
    }
    return String(decoding: bytes, as: UTF8.self)
  }
}

// A caller and a private worker have separate ledgers. A hint can never
// suppress a Git inventory or a check for files added by a previous client.
final class FileIndex {
  private let url: URL?
  private var known = [FileStamp: String]()
  private var used = [FileStamp: String]()
  private(set) var reads = 0
  private(set) var hits = 0
  private var dirty = false
  private static let version = Data("peckish-stat-1\0".utf8)
  static var enabled: Bool { getenv("PECKISH_REHASH") == nil }

  init(at url: URL?, previous: FileIndex? = nil) {
    self.url = url
    guard Self.enabled else { return }
    if let previous {
      known = previous.used
      return
    }
    guard let url, let data = try? Data(contentsOf: url),
      data.count >= 32 + Self.version.count, data.starts(with: Self.version),
      (data.count - 32 - Self.version.count) % MemoryLayout<IndexedFile>.stride == 0,
      data.suffix(32).elementsEqual(SHA256.hash(data: data.dropLast(32)))
    else { return }
    data.withUnsafeBytes { buffer in
      for offset in stride(
        from: Self.version.count, to: data.count - 32, by: MemoryLayout<IndexedFile>.stride)
      {
        let record = buffer.loadUnaligned(fromByteOffset: offset, as: IndexedFile.self)
        known[record.stamp] = record.hash
      }
    }
  }

  func hash(_ path: String, _ info: stat) throws -> String {
    let stamp = FileStamp(info)
    if stamp.cacheable, let value = known[stamp] {
      hits += 1
      used[stamp] = value
      return value
    }
    reads += 1
    let bytes = try Data(
      contentsOf: URL(fileURLWithPath: path, isDirectory: false), options: .mappedIfSafe)
    let hash = digest(bytes)
    var after = stat()
    guard lstat(path, &after) == 0, FileStamp(after) == stamp else { throw ChangedDuringBuild() }
    if stamp.cacheable { used[stamp] = hash }
    dirty = true
    return hash
  }

  func record(_ path: String, hash: String) throws {
    var info = stat()
    guard lstat(path, &info) == 0, info.st_mode & S_IFMT == S_IFREG else {
      throw ChangedDuringBuild()
    }
    let stamp = FileStamp(info)
    if stamp.cacheable { used[stamp] = hash }
    dirty = true
  }

  func save() {
    guard let url, Self.enabled, dirty || known.count != used.count else { return }
    var data = Self.version
    data.reserveCapacity(Self.version.count + used.count * MemoryLayout<IndexedFile>.stride + 32)
    for (stamp, value) in used {
      var record = IndexedFile(stamp: stamp, hash: value)
      withUnsafeBytes(of: &record) { data.append(contentsOf: $0) }
    }
    data.append(contentsOf: SHA256.hash(data: data))
    do {
      try directory(url.deletingLastPathComponent())
      try data.write(to: url, options: .atomic)
    } catch { note("[peckish] Could not save input index. Next run will read files again.") }
  }
}
