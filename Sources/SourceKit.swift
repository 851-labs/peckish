import Darwin
import Foundation
import SwiftParser

private typealias Object = [String: Any]

// SourceKit-LSP is a single serial peer. Its editor documents use the paths
// in the one prepared package. No editor changes are written back.
final class SwiftSession {
  private let process = Process()
  private let input = Pipe(), output = Pipe()
  private var buffer = Data()
  private var sequence = 0
  private var docVersions: [String: Int] = [:]
  private var active: Set<String> = []
  private var ready: Set<String> = []
  private var activeBranches: [String: Set<Int>] = [:]
  private var recency: [String] = []
  private let root: URL, module: String, base: [String: String]
  private var method: String? = nil

  init(root: URL, module: String, base: [String: String], first: String) throws {
    self.root = root
    self.module = module
    self.base = base
    process.executableURL = URL(fileURLWithPath: "/usr/bin/xcrun")
    process.arguments = ["sourcekit-lsp"]
    process.currentDirectoryURL = root
    process.standardInput = input
    process.standardOutput = output
    try process.run()
    do {
      let settings: Object = [
        "experimentalFeatures": ["sourcekit-options-request"],
        "backgroundIndexing": false, "buildSettingsTimeout": 60000,
      ]
      let caps: Object = [
        "textDocument": [
          "diagnostic": ["dynamicRegistration": false, "relatedDocumentSupport": true]
        ],
        "workspace": ["diagnostics": ["refreshSupport": true]],
      ]
      _ = try request(
        "initialize",
        [
          "processId": ProcessInfo.processInfo.processIdentifier,
          "rootUri": root.absoluteString,
          "workspaceFolders": [["uri": root.absoluteString, "name": root.lastPathComponent]],
          "initializationOptions": settings, "capabilities": caps,
        ])
      try notify("initialized", [:])
      try prepare(first)
    } catch {
      close()
      throw error
    }
  }

  func close() {
    guard process.isRunning else { return }
    _ = try? request("shutdown", NSNull(), timeout: 2)
    try? notify("exit", NSNull())
    try? input.fileHandleForWriting.close()
    for _ in 0..<25 {
      if !process.isRunning { return }
      usleep(20_000)
    }
    if process.isRunning { process.terminate() }
  }

  private func send(_ obj: Object) throws {
    var body = obj
    body["jsonrpc"] = "2.0"
    let data = try JSONSerialization.data(withJSONObject: body)
    try input.fileHandleForWriting.write(
      contentsOf: Data("Content-Length: \(data.count)\r\n\r\n".utf8) + data)
  }

  private func receive(deadline: Int) throws -> Object {
    let delim = Data("\r\n\r\n".utf8)
    while true {
      if let span = buffer.range(of: delim) {
        let header = String(decoding: buffer[..<span.lowerBound], as: UTF8.self)
        guard
          let line = header.components(separatedBy: "\r\n").first(where: {
            $0.lowercased().hasPrefix("content-length:")
          }),
          let count = Int(
            line.dropFirst("content-length:".count).trimmingCharacters(in: .whitespaces)),
          count >= 0, count <= 32_000_000
        else { throw Failure("Unexpected LSP header.") }
        let end = span.upperBound + count
        if end <= buffer.endIndex {
          let packet = buffer[span.upperBound..<end]
          buffer.removeSubrange(buffer.startIndex..<end)
          guard let object = try JSONSerialization.jsonObject(with: packet) as? Object else {
            throw Failure("Malformed SourceKit reply.")
          }
          return object
        }
      } else if buffer.count > 8192 {
        throw Failure("Overlong LSP header.")
      }
      let remaining = deadline - timeMS()
      guard remaining > 0 else { throw Failure("SourceKit deadline exceeded.") }
      var fd = pollfd(
        fd: output.fileHandleForReading.fileDescriptor, events: Int16(POLLIN), revents: 0)
      let n = poll(&fd, 1, Int32(remaining))
      if n < 0 && errno == EINTR { continue }
      guard n > 0 else { throw Failure("SourceKit timed out.") }
      var bytes = [UInt8](repeating: 0, count: 65536)
      let nbytes = Darwin.read(fd.fd, &bytes, bytes.count)
      guard nbytes > 0 else { throw Failure("SourceKit disconnected.") }
      buffer.append(contentsOf: bytes.prefix(nbytes))
    }
  }

  private func notify(_ method: String, _ params: Any) throws {
    try send(["method": method, "params": params])
  }

  private func request(_ method: String, _ params: Any, timeout: Int = 45) throws -> Any {
    sequence += 1
    let deadline = timeMS() + 1000 * timeout
    try send(["id": sequence, "method": method, "params": params])
    while true {
      let msg = try receive(deadline: deadline)
      if let request = msg["method"] as? String {
        guard let id = msg["id"] else { continue }
        switch request {
        case "workspace/diagnostic/refresh", "window/workDoneProgress/create":
          try send(["id": id, "result": NSNull()])
        case "workspace/configuration":
          let items = (msg["params"] as? Object)?["items"] as? [Object] ?? []
          try send(["id": id, "result": items.map { _ in NSNull() }])
        default:
          try send(["id": id, "error": ["code": -32601, "message": "Unsupported client method"]])
        }
        continue
      }
      guard msg["id"] as? Int == sequence else { continue }
      if let err = msg["error"] as? Object {
        if (err["code"] as? Int) == -32601 { throw MissingMethod() }
        throw Failure("\(method) failed. \(err["message"] ?? "Unknown LSP error")")
      }
      return msg["result"] ?? NSNull()
    }
  }
  private struct MissingMethod: Error {}

  private func uri(_ name: String) -> String { root.appendingPathComponent(name).absoluteString }

  private func options(_ path: String) throws {
    let params: Object = [
      "textDocument": ["uri": uri(path)], "prepareTarget": true, "allowFallbackSettings": false,
    ]
    let stop = timeMS() + 15_000
    while timeMS() < stop {
      let candidates =
        method.map { [$0] } ?? [
          "sourcekit/workspace/sourceKitOptions", "workspace/_sourceKitOptions",
        ]
      var settings: Object?
      for endpoint in candidates {
        do {
          settings = try request(endpoint, params) as? Object
          method = endpoint
          break
        } catch is MissingMethod { continue }
      }
      guard let s = settings else {
        throw Failure("This SourceKit-LSP lacks the required compiler settings request.")
      }
      if s["kind"] as? String == "normal", let args = s["compilerArguments"] as? [String],
        let k = args.firstIndex(of: "-module-name"), k + 1 < args.count, args[k + 1] == module,
        args.contains(root.appendingPathComponent(path).path)
      {
        return
      }
      usleep(80_000)
    }
    throw Failure("SourceKit did not return real \(module) settings for \(path).")
  }

  private func update(_ path: String, _ text: String) throws {
    let u = uri(path)
    let v = (docVersions[path] ?? 0) + 1
    docVersions[path] = v
    if v == 1 {
      try notify(
        "textDocument/didOpen",
        ["textDocument": ["uri": u, "languageId": "swift", "text": text, "version": 1] as Object])
    } else {
      try notify(
        "textDocument/didChange",
        [
          "textDocument": ["uri": u, "version": v] as Object,
          "contentChanges": [["text": text]],
        ])
    }
  }

  private func diagnostics(_ path: String) throws -> [Finding] {
    let result = try request("textDocument/diagnostic", ["textDocument": ["uri": uri(path)]])
    guard let obj = result as? Object, let items = obj["items"] as? [Object] else {
      throw Failure("No full diagnostic report for \(path).")
    }
    return try items.map { item in
      guard let range = item["range"] as? Object, let start = range["start"] as? Object,
        let line = start["line"] as? Int, let col = start["character"] as? Int,
        let message = item["message"] as? String
      else { throw Failure("Unexpected diagnostic format.") }
      let severity =
        [1: "error", 2: "warning", 3: "info", 4: "hint"][item["severity"] as? Int ?? 1] ?? "error"
      return Finding(
        path: path, line: line + 1, columnUTF16: col + 1, severity: severity, message: message)
    }
  }

  private func prepare(_ path: String) throws {
    guard !ready.contains(path), let text = base[path] else { return }
    try options(path)
    // A syntactically valid unresolved name requires semantic analysis.
    // An initially empty report by itself is inconclusive.
    let nonce = UUID().uuidString.replacingOccurrences(of: "-", with: "")
    let missing = "peckishMissing" + nonce
    let arms = Conditions(Parser.parse(source: text)).probe(nonce)
    try update(
      path, text + "\nprivate func peckishProbe\(nonce)() { _ = \(missing) }\n" + arms.text)
    let probe = try diagnostics(path)
    try update(path, text)
    guard probe.contains(where: { $0.severity == "error" && $0.message.contains(missing) }) else {
      throw Failure("Unable to confirm semantic checking in \(path).")
    }
    let originalIssues = try diagnostics(path)
    if let e = originalIssues.first(where: { $0.severity == "error" }) {
      throw Failure("SourceKit has a baseline diagnostic in \(path). \(e.message)")
    }
    activeBranches[path] = Set(
      arms.markers.indices.filter { i in
        probe.contains { $0.severity == "error" && $0.message.contains(arms.markers[i]) }
      })
    ready.insert(path)
    recency.append(path)
  }

  func unconfirmedBranches(_ plan: Plan) -> [String] {
    plan.conditionalEdits.keys.filter {
      !(plan.conditionalEdits[$0] ?? []).isSubset(of: activeBranches[$0] ?? [])
    }.sorted()
  }

  func check(_ edits: [String: String], plan: Plan) throws -> [Finding] {
    // Any new document's probe must run in a clean reference context.
    let needsPrep = plan.files.contains { !ready.contains($0) }
    for old in active where needsPrep || edits[old] == nil {
      guard let original = base[old] else { throw Failure("No original for \(old).") }
      try update(old, original)
    }
    // Retain only a bounded set of open documents. This is a shared
    // editor session, so retaining every file every agent touched would add up.
    let next = Set(plan.files)
    let newCount = next.subtracting(ready).count
    while ready.count + newCount > 2 * maxChecked,
      let old = recency.first(where: { !next.contains($0) })
    {
      try notify("textDocument/didClose", ["textDocument": ["uri": uri(old)]])
      activeBranches[old] = nil
      docVersions[old] = nil
      ready.remove(old)
      recency.removeAll { $0 == old }
    }
    if needsPrep { for path in plan.files { try prepare(path) } }
    recency.removeAll { next.contains($0) }
    recency.append(contentsOf: plan.files)
    // Install the whole new snapshot before asking about any member of it.
    for path in edits.keys.sorted() {
      if let text = edits[path] { try update(path, text) }
    }
    active = Set(edits.keys)
    var found: [Finding] = []
    for path in plan.files { found += try diagnostics(path) }
    return found
  }
}
