import Darwin
import Foundation

/// A cooperative, per-login CPU budget. The coordination path deliberately
/// does not include the checkout, toolchain, package, TMPDIR or PECKISH_HOME.
struct MachineScheduler {
  let root: URL
  let capacity: Int

  static func configuredBudget() throws -> Int {
    if let v = ProcessInfo.processInfo.environment["PECKISH_BUDGET"] {
      guard let n = Int(v), (1...512).contains(n) else {
        throw Failure("PECKISH_BUDGET must be between 1 and 512.")
      }
      return n
    }
    return max(1, ProcessInfo.processInfo.activeProcessorCount)
  }

  init() throws {
    capacity = try Self.configuredBudget()
    let path =
      ProcessInfo.processInfo.environment["PECKISH_SCHEDULER_DIR"]
      ?? "/private/tmp/peckish-\(getuid())-scheduler-v1"
    guard path.hasPrefix("/") else { throw Failure("Use an absolute PECKISH_SCHEDULER_DIR.") }
    root = URL(fileURLWithPath: path, isDirectory: true).standardizedFileURL
    try directory(root)
    var meta = stat()
    guard lstat(root.path, &meta) == 0, meta.st_mode & 0o077 == 0 else {
      throw Failure("The scheduling directory must be private to this account (0700).")
    }
  }

  private struct Job: Codable {
    let weight: Int
    let budget: Int
    let pid: Int32
    let label: String
  }

  private struct Queue {
    var used = 0
    var capacity: Int
    var waiting = [String]()
    var running = [Job]()
  }

  // This is called only with the queue mutex held. A live job keeps the
  // exclusive lock on its own ticket. Killed clients leave no permanent claim.
  private func inspect(except own: String? = nil) throws -> Queue {
    var result = Queue(capacity: capacity)
    for name in try FileManager.default.contentsOfDirectory(atPath: root.path).sorted() {
      guard name != own, name.hasPrefix("wait-") || name.hasPrefix("live-") else { continue }
      let file = root.item(name)
      let fd = open(file.path, O_RDWR | O_CLOEXEC | O_NOFOLLOW)
      if fd < 0 {
        if errno == ENOENT { continue }
        throw Failure("Cannot inspect scheduler ticket.")
      }
      defer { close(fd) }
      if flock(fd, LOCK_EX | LOCK_NB) == 0 {
        if unlink(file.path) != 0 && errno != ENOENT {
          throw Failure("Cannot reclaim an abandoned scheduler ticket.")
        }
        continue
      }
      guard errno == EWOULDBLOCK else { throw Failure("Cannot check queue lock.") }
      if name.hasPrefix("wait-") {
        result.waiting.append(name)
      } else {
        let job = try JSONDecoder().decode(Job.self, from: Data(contentsOf: file))
        result.capacity = min(result.capacity, job.budget)
        result.used += job.weight
        result.running.append(job)
      }
    }
    return result
  }

  func report() throws {
    let queue = try locked(root.item("mutex.lock")) { try inspect() }
    print(
      "Machine · \(queue.used)/\(queue.capacity) reserved jobs · \(queue.running.count) active · \(queue.waiting.count) waiting"
    )
    for item in queue.running {
      print("pid \(item.pid) · \(item.label) · \(item.weight) jobs")
    }
  }

  func withBudget<T>(_ requested: Int, label: String, _ body: () throws -> T) throws -> T {
    try withBudget(requested, idle: requested, label: label) { _ in try body() }
  }

  // A client preparing a plan or waiting for a worker is demand, even when
  // it does not hold a CPU ticket. Advertise that fact across repositories.
  func withClient<T>(_ body: () throws -> T) throws -> T {
    let file = root.item("client-" + String(getpid()) + "-" + UUID().uuidString)
    let fd = try locked(root.item("mutex.lock")) {
      let fd = open(file.path, O_CREAT | O_EXCL | O_CLOEXEC | O_RDWR | O_NOFOLLOW, 0o600)
      guard fd >= 0 else { throw Failure("Cannot announce Codevisor client.") }
      guard flock(fd, LOCK_EX | LOCK_NB) == 0 else {
        close(fd)
        unlink(file.path)
        throw Failure("Cannot lock client marker.")
      }
      return fd
    }
    defer {
      unlink(file.path)
      close(fd)
    }
    return try body()
  }

  private func hasPeers() throws -> Bool {
    let prefix = "client-" + String(getpid()) + "-"
    for name in try FileManager.default.contentsOfDirectory(atPath: root.path)
    where name.hasPrefix("client-") && !name.hasPrefix(prefix) {
      let file = root.item(name)
      let fd = open(file.path, O_RDWR | O_CLOEXEC | O_NOFOLLOW)
      if fd < 0 {
        if errno == ENOENT { continue }
        return true
      }
      defer { close(fd) }
      if flock(fd, LOCK_EX | LOCK_NB) != 0 { return true }
      unlink(file.path)
    }
    return false
  }

  // Try the repository's unmodified native command only when it can take
  // all its usual jobs immediately. Never wait at the head of the line to
  // get this optimization. A peer or a queued request gets normal sharing.
  func whenIdle<T>(_ requested: Int, label: String, _ body: () throws -> T) throws -> T? {
    guard requested <= capacity else { return nil }
    let decline: () -> T? = { nil }
    return try withBudget(requested, idle: requested, label: label, ifBusy: decline) { _ in
      try body()
    }
  }

  func withBudget<T>(
    _ requested: Int, idle: Int, label: String, ifBusy: (() -> T)? = nil, _ body: (Int) throws -> T
  ) throws -> T {
    let weight = min(capacity, max(1, requested))
    var granted = weight
    let ticket =
      String(format: "%020llu", DispatchTime.now().uptimeNanoseconds)
      + "-" + UUID().uuidString
    var name = "wait-" + ticket
    let gate = root.item("mutex.lock")
    let fd = try locked(gate) {
      let url = root.item(name)
      let fd = open(url.path, O_CREAT | O_EXCL | O_CLOEXEC | O_RDWR | O_NOFOLLOW, 0o600)
      guard fd >= 0 else { throw Failure("Cannot create scheduler ticket.") }
      do {
        guard flock(fd, LOCK_EX | LOCK_NB) == 0 else { throw Failure("Cannot lock ticket.") }
        return fd
      } catch {
        unlink(url.path)
        close(fd)
        throw error
      }
    }
    // Only unlink a ticket while holding the mutex. On cancellation an
    // unlocked stray file will instead be reclaimed at the next inspection.
    defer {
      _ = try? locked(gate) { unlink(root.item(name).path) }
      close(fd)
    }
    let waitingAt = timeMS()
    var reported = false
    while true {
      let admitted = try locked(gate) {
        let q = try inspect(except: name)
        guard q.used + weight <= q.capacity, q.waiting.first.map({ $0 > name }) ?? true
        else { return false }
        if ifBusy != nil {
          guard q.used == 0, q.waiting.isEmpty, try !hasPeers() else { return false }
        }
        if idle > weight, q.used == 0, q.waiting.isEmpty, try !hasPeers() {
          granted = min(q.capacity, idle)
        }
        let job = Job(weight: granted, budget: capacity, pid: getpid(), label: label)
        try FileHandle(fileDescriptor: fd, closeOnDealloc: false).write(contentsOf: json(job))
        let active = "live-" + ticket
        guard rename(root.item(name).path, root.item(active).path) == 0 else {
          throw Failure("Cannot activate scheduler ticket.")
        }
        name = active
        return true
      }
      if admitted { break }
      if let ifBusy { return ifBusy() }
      if !reported {
        note("[peckish] Waiting for shared machine capacity · \(label) · \(weight) jobs")
        reported = true
      }
      try requireActiveBuild()
      usleep(80_000)
    }
    note(
      "[peckish] Machine reservation · \(label) · \(granted)/\(capacity) · waited \(timeMS() - waitingAt) ms"
    )
    try requireActiveBuild()
    return try body(granted)
  }
}
