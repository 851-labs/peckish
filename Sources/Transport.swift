import Darwin
import Foundation

private let frameLimit = 16_000_000
private func failure(_ what: String) -> Failure {
  Failure("\(what) (\(String(cString: strerror(errno)))).")
}
private func checkSocket(_ fd: Int32) throws {
  guard fd >= 0 else { throw failure("Could not create local socket") }
  _ = fcntl(fd, F_SETFD, FD_CLOEXEC)
}
private func timeout(_ fd: Int32, seconds: Int) {
  var value = timeval(tv_sec: seconds, tv_usec: 0)
  for option in [SO_RCVTIMEO, SO_SNDTIMEO] {
    _ = setsockopt(fd, SOL_SOCKET, option, &value, socklen_t(MemoryLayout<timeval>.size))
  }
}

private func writeFrame<T: Encodable>(_ object: T, to fd: Int32) throws {
  let bytes = try json(object)
  guard bytes.count <= frameLimit else { throw Failure("Oversized local message.") }
  var count = UInt32(bytes.count).bigEndian
  let packet = withUnsafeBytes(of: &count) { Data($0) } + bytes
  try packet.withUnsafeBytes { buf in
    guard let p = buf.baseAddress else { throw Failure("Missing message.") }
    var offset = 0
    while offset < buf.count {
      let n = send(fd, p.advanced(by: offset), buf.count - offset, 0)
      if n < 0 && errno == EINTR { continue }
      guard n > 0 else { throw failure("Local send failed") }
      offset += n
    }
  }
}

private func readFrame<T: Decodable>(from fd: Int32) throws -> T {
  func readBytes(_ n: Int) throws -> Data {
    var d = Data(count: n)
    try d.withUnsafeMutableBytes { buf in
      guard let p = buf.baseAddress else { throw Failure("Empty packet.") }
      var offset = 0
      while offset < n {
        let got = recv(fd, p.advanced(by: offset), n - offset, 0)
        if got < 0 && errno == EINTR { continue }
        guard got > 0 else {
          throw Failure("Server unavailable, disconnected or timed out. Run the regular build.")
        }
        offset += got
      }
    }
    return d
  }
  let n = try readBytes(4).reduce(0) { ($0 << 8) | Int($1) }
  guard n > 0 && n <= frameLimit else { throw Failure("Unexpected frame length.") }
  return try JSONDecoder().decode(T.self, from: readBytes(n))
}

struct Endpoint {
  let dir: URL
  var info: URL { dir.appendingPathComponent("session.json") }
  var socketPath: String { dir.appendingPathComponent("sock").path }

  init(key: String) throws {
    dir = URL(fileURLWithPath: "/tmp/peckish-\(getuid())-\(key)", isDirectory: true)
    if mkdir(dir.path, 0o700) != 0 && errno != EEXIST {
      throw failure("Cannot create the session directory")
    }
    var s = stat()
    guard lstat(dir.path, &s) == 0, s.st_uid == getuid(), s.st_mode & S_IFMT == S_IFDIR,
      s.st_mode & 0o077 == 0
    else { throw Failure("Unsafe session directory.") }
  }

  func lock() throws -> Int32 {
    let fd = open(
      dir.appendingPathComponent("lock").path, O_RDWR | O_CLOEXEC | O_CREAT | O_NOFOLLOW, 0o600)
    guard fd >= 0 else { throw failure("Cannot open session lock") }
    guard flock(fd, LOCK_EX | LOCK_NB) == 0 else {
      close(fd)
      throw Failure("A Peckish server already owns this Git package.")
    }
    return fd
  }

  private func address(_ action: (UnsafePointer<sockaddr>, socklen_t) -> Int32) throws -> Int32 {
    var a = sockaddr_un()
    a.sun_family = sa_family_t(AF_UNIX)
    a.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
    let bytes = Array(socketPath.utf8) + [UInt8(0)]
    guard bytes.count <= MemoryLayout.size(ofValue: a.sun_path) else {
      throw Failure("Long socket path.")
    }
    withUnsafeMutableBytes(of: &a.sun_path) { p in p.copyBytes(from: bytes) }
    return withUnsafePointer(to: &a) { addr in
      addr.withMemoryRebound(to: sockaddr.self, capacity: 1) {
        action($0, socklen_t(MemoryLayout<sockaddr_un>.size))
      }
    }
  }

  func session() throws -> Session {
    guard let meta = try? Data(contentsOf: info),
      let s = try? JSONDecoder().decode(Session.self, from: meta),
      s.version == protocolID
    else {
      throw Failure(
        "Start peckish serve --target NAME in a clean reference worktree of this package.")
    }
    return s
  }

  func sendRequest(_ request: Request) throws -> Answer {
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    try checkSocket(fd)
    defer { close(fd) }
    timeout(fd, seconds: 120)
    guard try address({ connect(fd, $0, $1) }) == 0 else {
      throw Failure("Cannot reach Peckish. Start peckish serve --target NAME in a clean package.")
    }
    try writeFrame(request, to: fd)
    return try readFrame(from: fd)
  }

  func serve(_ session: Session, handler: (Request) throws -> Answer) throws {
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    try checkSocket(fd)
    defer { close(fd) }
    unlink(socketPath)
    guard try address({ bind(fd, $0, $1) }) == 0 else {
      throw failure("Cannot bind Peckish socket")
    }
    defer {
      unlink(socketPath)
      unlink(info.path)
    }
    guard listen(fd, 64) == 0 else { throw failure("Cannot start Peckish listener") }
    try json(session).write(to: info, options: .atomic)
    note(
      "Peckish ready · \(session.target) · \(session.paths.count) sources · \(session.base.prefix(10)) · \(timeMS()) ms"
    )
    while !interrupted {
      var waitFD = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
      let status = poll(&waitFD, 1, 500)
      if status == 0 || (status < 0 && errno == EINTR) { continue }
      if status < 0 { throw failure("Poll failed") }
      let client = accept(fd, nil, nil)
      try checkSocket(client)
      defer { close(client) }
      timeout(client, seconds: 6)
      let req: Request
      do { req = try readFrame(from: client) } catch {
        try? writeFrame(Answer("unavailable", String(describing: error)), to: client)
        continue
      }
      guard req.epoch == session.epoch else {
        try? writeFrame(Answer("superseded", "The reference changed. Retry."), to: client)
        continue
      }
      if req.action == "stop" {
        try? writeFrame(Answer("stopped"), to: client)
        return
      }
      if req.action == "status" {
        var reply = Answer(
          "ready", "\(session.target) · \(session.paths.count) files · \(session.base.prefix(10))")
        reply.target = session.target
        reply.base = session.base
        try? writeFrame(reply, to: client)
        continue
      }
      let paths = Set(session.paths)
      guard req.action == "check", !req.edits.isEmpty, req.edits.count <= maxFiles,
        req.edits.keys.allSatisfy({ paths.contains($0) }),
        req.edits.values.reduce(0, { $0 + $1.utf8.count }) <= maxPatch
      else {
        try? writeFrame(Answer("needs_build", "Unsupported change set."), to: client)
        continue
      }
      let reply: Answer
      do { reply = try handler(req) } catch {
        // Never recycle a partially updated compiler session.
        try? writeFrame(Answer("unavailable", String(describing: error)), to: client)
        throw error
      }
      try? writeFrame(reply, to: client)
    }
  }
}

nonisolated(unsafe) private var stopRequested: sig_atomic_t = 0
private var interrupted: Bool { stopRequested != 0 }
func trapSignals() {
  signal(SIGINT) { _ in stopRequested = 1 }
  signal(SIGTERM) { _ in stopRequested = 1 }
}
