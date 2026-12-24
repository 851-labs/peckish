import Darwin
import Foundation

/// Keep Swift Build's objects, products and database together. They contain
/// absolute paths, so a bundle may only be used in the worker that created
/// it. Module caches, SwiftPM checkouts and Codevisor's shared artifacts
/// stay at that worker. Never combine individual objects from two builds.
struct CodevisorStore {
  let lane: URL
  let context: String
  let key: String
  let agent: String
  let keep: Int
  let fm = FileManager.default

  var dir: URL { lane.item("codevisor") }
  var root: URL { dir.item("workspace") }
  private var build: URL { root.item("packages/swift/.build") }
  var busy: URL { dir.item("busy") }
  private var receipt: URL { dir.item("context") }
  private var current: URL { dir.item("active.json") }
  private var privateSlot: URL { dir.item("private-retry") }
  private var retry: URL { privateSlot.item("owner.json") }
  private var dependencies: URL { dir.item("compiled-context") }
  private var stored: URL { dir.item("snapshots") }
  private let parts = [
    "out/Intermediates.noindex", "out/Products", "manifest.pif", ".peckish-outputs",
  ]
  private struct Record: Codable {
    let key: String
    let worktree: String
    let context: String
    let finished: Double
    let integrity: String
  }
  private func read(_ file: URL) -> Record? {
    guard let data = try? Data(contentsOf: file),
      let state = try? JSONDecoder().decode(Record.self, from: data),
      state.key.utf8.count == 64, state.key.allSatisfy({ $0.isHexDigit }), state.context == context
    else { return nil }
    return state
  }
  // A status timestamp can change well after a build (e.g. Spotlight
  // or extended attributes). It invalidates the digest memo, never the
  // artifact by itself. A SHA-256 of actual bytes is the final authority.
  // SwiftPM still validates incremental correctness and runs live tests.
  private func signature(_ folder: URL, clonedFrom: URL? = nil) throws -> String {
    let products = folder.item("out/Products/Debug")
    let entries = FileIndex(at: folder.item(".peckish-outputs"))
    let prior = clonedFrom.map { FileIndex(at: $0.item(".peckish-outputs")) }
    var items = [String: String]()
    func identify(_ url: URL) throws {
      var st = stat()
      guard lstat(url.path, &st) == 0, st.st_mode & S_IFMT == S_IFREG, st.st_size > 0 else {
        throw Failure("Incomplete Swift build artifacts.")
      }
      let name = String(url.path.dropFirst(folder.path.count + 1))
      let hash: String
      if let source = clonedFrom?.item(name), let prior {
        // clonefile made this new inode from the validated original while
        // the worker was locked. Transfer its digest to the clone's stamp.
        var before = stat()
        guard lstat(source.path, &before) == 0, before.st_size == st.st_size,
          before.st_mode == st.st_mode
        else { throw Failure("Snapshot changed while cloning.") }
        hash = try prior.hash(source.path, before)
        try entries.record(url.path, hash: hash)
      } else {
        hash = try entries.hash(url.path, st)
      }
      items[name] = String(st.st_mode) + ":" + hash
    }
    try identify(folder.item("out/Intermediates.noindex/XCBuildData/build.db"))
    var tests = 0
    for name in try fm.contentsOfDirectory(atPath: products.path).sorted() {
      if name.hasSuffix(".xctest") {
        let target = String(name.dropLast(7))
        try identify(products.item(name).item("Contents/MacOS").item(target))
        tests += 1
      } else if name.hasSuffix(".a") {
        try identify(products.item(name))
      }
    }
    guard tests > 0 else { throw Failure("No Swift test products at the default build path.") }
    entries.save()
    return digest(try json(items))
  }
  private func state(_ id: String) -> URL { stored.item(id) }
  private func all() throws -> [Record] {
    try fm.contentsOfDirectory(atPath: stored.path).compactMap { id in
      guard id.utf8.count == 64, let info = read(state(id).item("ready.json")), info.key == id
      else { return nil }
      return info
    }.sorted { $0.finished > $1.finished }
  }

  private func freeBytes() -> UInt64 {
    var info = statfs()
    guard statfs(dir.path, &info) == 0 else { return 0 }
    return info.f_bavail * UInt64(info.f_bsize)
  }
  private var reserve: UInt64 {
    let raw = ProcessInfo.processInfo.environment["PECKISH_MIN_FREE_GIB"].flatMap(UInt64.init) ?? 8
    return min(raw, 1024) * 1024 * 1024 * 1024
  }
  private var retention: CodevisorRetention {
    CodevisorRetention(keep: keep, reserve: reserve)
  }

  private func trim(allocating: Bool) throws {
    var list = try all().map { ($0, state($0.key)) }
    if let record = read(retry) {
      list.append((record, privateSlot))
      list.sort { $0.0.finished > $1.0.finished }
    }
    let policy = retention
    let pool = lane.deletingLastPathComponent()
    while !list.isEmpty {
      let free = freeBytes()
      guard free < policy.reserve || list.count >= keep else { break }
      let index = policy.victim(
        owners: list.map { $0.0.worktree }, free: free, allocating: allocating
      ) {
        $0 != agent && CodevisorRetention.requested($0, in: pool)
      }
      guard let index else {
        note("[peckish] Kept recently used or requested Swift state under disk pressure")
        break
      }
      let (info, path) = list.remove(at: index)
      try fm.removeItem(at: path)
      let reason = list.count + 1 >= keep ? "retention limit" : "free space"
      note("[peckish] Evicted Swift state · \(info.key.prefix(12)) · \(reason)")
    }
  }

  // No worktree can inherit a failed live tree. A previously verified checkpoint
  // for another client remains valid independently of that failure.
  private func recover(_ reason: String) throws -> (String, String) {
    if let record = try pendingRetry() {
      if (try? signature(privateSlot)) == record.integrity {
        try moveParts(from: privateSlot, to: build)
        try fm.removeItem(at: privateSlot)
        return ("incremental", "private retry")
      }
      try fm.removeItem(at: privateSlot)
    }
    if present(stored) {
      let candidates = try all()
      if candidates.isEmpty { try fm.removeItem(at: stored) }
      if let record = candidates.first(where: { $0.key == key })
        ?? candidates.first(where: { $0.worktree == agent })
      {
        let saved = state(record.key)
        if (try? signature(saved)) == record.integrity {
          try moveParts(from: saved, to: build)
          try fm.removeItem(at: saved)
          return ("incremental", "recovered worktree")
        }
        try fm.removeItem(at: saved)
      }
    }
    return ("cold", reason)
  }

  private func moveParts(from: URL, to: URL) throws {
    for name in parts {
      let source = from.item(name)
      let target = to.item(name)
      if present(target) { try fm.removeItem(at: target) }
      if present(source) {
        try directory(target.deletingLastPathComponent())
        try fm.moveItem(at: source, to: target)
      }
    }
  }

  private func fork(_ active: Record) throws -> Bool {
    let dest = state(active.key)
    if present(dest) { try fm.removeItem(at: dest) }
    try directory(dest)
    do {
      for name in parts {
        if name == ".peckish-outputs" { continue }
        let source = build.item(name)
        let target = dest.item(name)
        if !present(source) { continue }
        try directory(target.deletingLastPathComponent())
        if !cloneSnapshotPart(source, target) {
          throw Failure("Could not clone \(name) on this volume.")
        }
      }
      guard try signature(dest, clonedFrom: build) == active.integrity else {
        throw Failure("Snapshot digest mismatch.")
      }
      try json(active).write(to: dest.item("ready.json"), options: .atomic)
      return true
    } catch {
      try fm.removeItem(at: dest)
      note("[peckish] Retaining one rolling build · \(error)")
      return false
    }
  }

  // SwiftPM already finished compiling when a test assertion failed. Park
  // the products outside the live workspace and successful snapshots. This
  // single slot can survive a handoff to a queued client. Only the same
  // checkout with identical inputs can use it, and it still runs SwiftPM
  // and the native tests. An interruption cannot create a success receipt.
  func retainPrivateRetry() throws {
    guard !present(receipt), !present(current), !present(busy) else { return }
    let info = Record(
      key: key, worktree: agent, context: context, finished: Date().timeIntervalSince1970,
      integrity: try signature(build))
    if present(privateSlot) { try fm.removeItem(at: privateSlot) }
    try moveParts(from: build, to: privateSlot)
    try json(info).write(to: retry, options: .atomic)
    // Dependencies were prepared successfully. Preserve checkout mtimes
    // for previously successful states even when the requester changes.
    try Data(context.utf8).write(to: dependencies, options: .atomic)
    note("[peckish] Tests failed · keeping compiled products private for an identical retry")
  }

  var hasPrivateRetry: Bool {
    guard let record = read(retry) else { return false }
    return record.key == key && record.worktree == agent
  }

  private func pendingRetry() throws -> Record? {
    guard present(privateSlot) else { return nil }
    guard let record = read(retry),
      record.worktree == agent ? record.key == key : keep > 1 && freeBytes() >= retention.low
    else {
      try fm.removeItem(at: privateSlot)
      return nil
    }
    return record.worktree == agent ? record : nil
  }

  /// Returned mode measures which state the build will validate. A matching
  /// worktree moves back without copying. A previously unseen client causes
  /// one APFS fork on demand, never on every completed job.
  func begin() throws -> (String, String) {
    try directory(lane)
    try directory(dir)
    guard !present(busy) else {
      throw Failure(
        "This worker was interrupted. Check that its tools have exited before removing \(busy.path)."
      )
    }
    let prepared = (try? String(contentsOf: dependencies, encoding: .utf8)) == context
    if present(dependencies) { try fm.removeItem(at: dependencies) }
    let ready = (try? String(contentsOf: receipt, encoding: .utf8)) == context && present(root)
    if present(receipt) { try fm.removeItem(at: receipt) }
    let active = ready ? read(current) : nil
    if present(current) { try fm.removeItem(at: current) }
    guard ready else {
      if !prepared && present(root) { try fm.removeItem(at: root) }
      return try recover("no compatible build")
    }
    guard let active else { return ("incremental", "rolling state") }
    if (try? signature(build)) != active.integrity {
      if present(build) { try fm.removeItem(at: build) }
      return try recover("damaged active products")
    }
    if active.key == key { return ("incremental", "exact snapshot") }
    try directory(stored)
    let list = try all()
    let pending = try pendingRetry()
    let desired =
      pending ?? list.first(where: { $0.key == key })
      ?? (active.worktree == agent ? nil : list.first(where: { $0.worktree == agent }))
    if let desired {
      let saved = pending == nil ? state(desired.key) : privateSlot
      if (try? signature(saved)) == desired.integrity {
        let destination = state(active.key)
        if present(destination) { try fm.removeItem(at: destination) }
        try moveParts(from: build, to: destination)
        try json(active).write(to: destination.item("ready.json"), options: .atomic)
        try moveParts(from: saved, to: build)
        try fm.removeItem(at: saved)
        if pending != nil { return ("incremental", "private retry") }
        return ("incremental", desired.key == key ? "exact snapshot" : "resumed worktree")
      }
      try fm.removeItem(at: saved)
      note("[peckish] Ignored damaged snapshot · \(desired.key.prefix(12))")
    }
    if active.worktree == agent { return ("incremental", "resumed worktree") }
    try trim(allocating: true)
    if keep > 1, freeBytes() >= reserve, try fork(active) {
      return ("incremental", "forked build")
    }
    return ("incremental", "rolling state")
  }

  func finish() throws {
    if read(retry)?.worktree == agent { try fm.removeItem(at: privateSlot) }
    if let seal = try? signature(build) {
      let info = Record(
        key: key, worktree: agent, context: context, finished: Date().timeIntervalSince1970,
        integrity: seal)
      try json(info).write(to: current, options: .atomic)
      if present(stored) {
        for record in try all() where record.key == key || record.worktree == agent {
          try fm.removeItem(at: state(record.key))
        }
        try trim(allocating: false)
      }
    } else {
      note("[peckish] No compatible Swift Build snapshot layout · rolling state only")
    }
    try Data(agent.utf8).write(to: dir.item("last-worktree"), options: .atomic)
    try Data(context.utf8).write(to: receipt, options: .atomic)
  }
}

/// Use clonefile only on individual files. Asking APFS to clone whole
/// directory trees can stall on a busy volume. Never follow symlinks or
/// silently make a physical copy of a multi-gigabyte checkpoint.
private func cloneSnapshotPart(_ from: URL, _ to: URL) -> Bool {
  func copy(_ src: String, _ dst: String) -> Bool {
    var info = stat()
    guard lstat(src, &info) == 0 else { return false }
    switch info.st_mode & S_IFMT {
    case S_IFDIR:
      guard mkdir(dst, 0o700) == 0,
        let names = try? FileManager.default.contentsOfDirectory(atPath: src)
      else { return false }
      for name in names {
        if !copy(src + "/" + name, dst + "/" + name) { return false }
      }
      var dates = [info.st_atimespec, info.st_mtimespec]
      return utimensat(AT_FDCWD, dst, &dates, AT_SYMLINK_NOFOLLOW) == 0
    case S_IFLNK, S_IFREG:
      return clonefile(src, dst, UInt32(CLONE_NOFOLLOW)) == 0
    default: return false
    }
  }
  return copy(from.path, to.path)
}
