import Darwin
import Foundation

/// The threshold for allocating more space is deliberately higher than
/// the threshold for discarding a useful working set. Reusing a checkpoint
/// needs renames only. Evicting it can mean a new clone and a large rebuild.
struct CodevisorRetention {
  let keep: Int
  let reserve: UInt64

  var low: UInt64 {
    reserve - min(reserve / 4, 4 * 1024 * 1024 * 1024)
  }

  // Each Codevisor command holds the checkout lock before planning and
  // keeps it through execution. Never block a worker on a client that may
  // itself be queued for this worker. A crashed client releases its lock.
  static func requested(_ owner: String, in pool: URL) -> Bool {
    guard owner.utf8.count == 32, owner.allSatisfy({ $0.isHexDigit }) else { return false }
    let file = pool.appendingPathComponent(owner + ".lock")
    let fd = open(file.path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK)
    guard fd >= 0 else { return false }
    defer { close(fd) }
    guard flock(fd, LOCK_SH | LOCK_NB) != 0 else { return false }
    return errno == EWOULDBLOCK || errno == EINTR
  }

  /// Saved clients only, most recent first. The active client also uses
  /// one slot. If count or space is critical, even a pending client may
  /// lose a checkpoint. Prefer the oldest unused state in all cases.
  func victim(
    owners: [String], free: UInt64, allocating: Bool, requested: (String) -> Bool
  ) -> Int? {
    guard !owners.isEmpty else { return nil }
    let required = owners.count >= keep || free < low
    guard required || free < reserve else { return nil }
    for i in owners.indices.reversed() {
      // When publishing a result, keep the last peer available for a
      // return. A new fork can reclaim that idle slot before it allocates.
      if !required && !allocating && i == 0 { continue }
      if !requested(owners[i]) { return i }
    }
    return required ? owners.count - 1 : nil
  }
}
