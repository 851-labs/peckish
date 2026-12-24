import CryptoKit
import Foundation

struct Failure: Error, CustomStringConvertible {
  let description: String
  init(_ text: String) { description = text }
}

func note(_ line: String) {
  FileHandle.standardError.write(Data((line + "\n").utf8))
}

let maxPatch = 2_000_000
let maxFiles = 8
let maxChecked = 12
let protocolID = 1
let clockStart = ProcessInfo.processInfo.systemUptime
func timeMS() -> Int { Int((ProcessInfo.processInfo.systemUptime - clockStart) * 1000) }
func digest(_ bytes: Data) -> String {
  let alphabet = Array("0123456789abcdef".utf8)
  var result = [UInt8]()
  result.reserveCapacity(64)
  for b in SHA256.hash(data: bytes) {
    result.append(alphabet[Int(b >> 4)])
    result.append(alphabet[Int(b & 15)])
  }
  return String(decoding: result, as: UTF8.self)
}

func json<T: Encodable>(_ x: T) throws -> Data {
  let e = JSONEncoder()
  e.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
  return try e.encode(x)
}

struct Session: Codable {
  let epoch: String
  let version: Int
  let target: String
  let base: String
  let paths: [String]
}

struct Request: Codable {
  let epoch: String
  let action: String
  let edits: [String: String]
}

struct Finding: Codable {
  let path: String
  let line: Int
  let columnUTF16: Int
  let severity: String
  let message: String
}

struct Answer: Codable {
  var status: String
  var detail: String = ""
  var target: String = ""
  var base: String = ""
  var snapshot: String = ""
  var changed: [String] = []
  var probed: [String] = []
  var affectedNames: [String] = []
  var diagnostics: [Finding] = []
  var serverMs: Int = 0
  var elapsedMs: Int = 0
  let buildVerified: Bool
  init(_ status: String, _ detail: String = "") {
    self.status = status
    self.detail = detail
    self.buildVerified = false
  }
  var code: Int32 {
    switch status {
    case "no_issues_in_scope", "stopped", "ready": return 0
    case "issues": return 1
    case "superseded": return 3
    default: return 2
    }
  }
  func summary() -> String {
    var lines = diagnostics.map { d in
      "\(d.path):\(d.line):\(d.columnUTF16): \(d.severity): \(d.message)"
    }
    if !probed.isEmpty {
      lines += [
        "Checked \(probed.count) Swift file(s) in \(target) · \(elapsedMs) ms · snapshot \(snapshot.prefix(12))"
      ]
      let extras = probed.filter { !changed.contains($0) }
      for e in extras { lines.append("  + possible caller \(e)") }
    }
    lines.append("Peckish \(status)" + (detail.isEmpty ? "" : " — \(detail)"))
    return lines.joined(separator: "\n")
  }
}

@discardableResult func command(
  _ program: String, _ args: [String], at dir: URL, forward: Bool = false
) throws -> Data {
  let p = Process()
  let out = Pipe()
  p.executableURL = URL(fileURLWithPath: program)
  p.arguments = args
  p.currentDirectoryURL = dir
  p.standardInput = FileHandle.nullDevice
  if forward { p.standardOutput = FileHandle.standardError } else { p.standardOutput = out }
  let exited = DispatchSemaphore(value: 0)
  p.terminationHandler = { _ in exited.signal() }
  try p.run()
  let result = forward ? Data() : out.fileHandleForReading.readDataToEndOfFile()
  exited.wait()
  guard p.terminationStatus == 0 else {
    throw Failure(
      "\(program) \(args.prefix(3).joined(separator: " ")) exited \(p.terminationStatus). Run the regular build in the worktree."
    )
  }
  return result
}

struct Repo {
  let root: URL
  let key: String
  init(requirePackage: Bool = true) throws {
    let root = URL(fileURLWithPath: FileManager.default.currentDirectoryPath, isDirectory: true)
      .resolvingSymlinksInPath()
    guard
      !requirePackage
        || FileManager.default.fileExists(atPath: root.appendingPathComponent("Package.swift").path)
    else {
      throw Failure("Run at a Swift package root with Package.swift, inside a Git worktree.")
    }
    let data = try command(
      "/usr/bin/git",
      [
        "--no-optional-locks", "rev-parse", "--path-format=absolute", "--git-common-dir",
        "--show-prefix",
      ], at: root)
    self.root = root
    self.key = String(digest(data).prefix(22))
  }

  func git(_ args: [String]) throws -> String {
    let data = try command("/usr/bin/git", ["--no-optional-locks"] + args, at: root)
    guard let s = String(data: data, encoding: .utf8) else {
      throw Failure("Git returned a non-UTF-8 path.")
    }
    return s
  }

  func head() throws -> String {
    try git(["rev-parse", "--verify", "HEAD"]).trimmingCharacters(in: .newlines)
  }

  func read(_ path: String) throws -> String {
    let url = root.appendingPathComponent(path).standardizedFileURL
    guard url.path.hasPrefix(root.path + "/"), url.path == url.resolvingSymlinksInPath().path,
      try url.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile == true
    else {
      throw Failure("Expected a regular file in the package at \(path).")
    }
    let data = try Data(contentsOf: url)
    guard data.count <= maxPatch, let text = String(data: data, encoding: .utf8),
      !text.contains("\0")
    else {
      throw Failure("Use the regular build for a binary, non-UTF-8 or large file at \(path).")
    }
    return text
  }

  func edits(vs revision: String, allow: Set<String>) throws -> [String: String] {
    let changes = try git([
      "diff", "--relative", "--no-ext-diff", "--no-textconv", "--no-renames",
      "--name-status", "-z", revision, "--", ".",
    ]).split(separator: "\0")
    guard changes.count % 2 == 0 else { throw Failure("Unexpected Git output.") }
    guard changes.count / 2 <= maxFiles else {
      throw Failure("More than \(maxFiles) edits. Run the normal build.")
    }
    var result: [String: String] = [:]
    var size = 0
    for i in stride(from: 0, to: changes.count, by: 2) {
      let path = String(changes[i + 1])
      guard changes[i] == "M", allow.contains(path) else {
        throw Failure("Unsupported package change at \(path). Build in the worktree.")
      }
      let text = try read(path)
      size += text.utf8.count
      guard size <= maxPatch else { throw Failure("Patch exceeds \(maxPatch) bytes.") }
      result[path] = text
    }
    let newFiles = try git([
      "ls-files", "-z", "--others", "--exclude-standard", "--", ".", ":(exclude).build/",
    ])
    if let first = newFiles.split(separator: "\0").first {
      throw Failure("Untracked package input at \(first). Build in the worktree.")
    }
    return result
  }

  func ensureBase(_ sha: String) throws {
    do { _ = try edits(vs: sha, allow: []) } catch {
      throw Failure("The reference package must stay clean. \(error)")
    }
  }

  func describe(_ target: String) throws -> (module: String, files: [String]) {
    struct Package: Decodable {
      struct Target: Decodable {
        let name, path, c99name: String
        let sources: [String]
      }
      let targets: [Target]
    }
    let data = try command(
      "/usr/bin/xcrun", ["swift", "package", "describe", "--type", "json"], at: root)
    let package = try JSONDecoder().decode(Package.self, from: data)
    guard let t = package.targets.first(where: { $0.name == target }) else {
      throw Failure("No SwiftPM target \(target). Check swift package describe.")
    }
    let paths = t.sources.filter { $0.hasSuffix(".swift") }.map {
      root.appendingPathComponent(t.path).appendingPathComponent($0).standardizedFileURL.path
    }
    guard !paths.isEmpty, paths.allSatisfy({ $0.hasPrefix(root.path + "/") }) else {
      throw Failure("Expected a target containing local Swift sources.")
    }
    return (t.c99name, paths.map { String($0.dropFirst(root.path.count + 1)) }.sorted())
  }
}
