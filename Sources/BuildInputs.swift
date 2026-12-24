import CryptoKit
import Darwin
import Foundation

extension URL {
  func item(_ name: String) -> URL { appendingPathComponent(name) }
}

func directory(_ url: URL) throws {
  try FileManager.default.createDirectory(
    at: url, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
  var st = stat()
  guard lstat(url.path, &st) == 0, st.st_mode & S_IFMT == S_IFDIR, st.st_uid == getuid() else {
    throw Failure("Expected a user-owned directory at \(url.path).")
  }
}

func present(_ url: URL) -> Bool {
  var st = stat()
  return lstat(url.path, &st) == 0
}

private struct SourceEntry: Codable, Equatable {
  let hash: String
  let executable: Bool

  init(_ url: URL) throws {
    var st = stat()
    guard lstat(url.path, &st) == 0, st.st_mode & S_IFMT == S_IFREG else {
      throw Failure(
        "Unsupported symlink, submodule or special file at \(url.path). Use the original build command."
      )
    }
    self.executable = st.st_mode & 0o111 != 0
    self.hash = digest(try Data(contentsOf: url, options: .mappedIfSafe))
  }
}

struct BuildInputs {
  let repo: Repo
  let revision: String
  let context: String
  private let files: [String: SourceEntry]
  var count: Int { files.count }
  var hashes: [String: String] { files.mapValues { $0.hash + ($0.executable ? "+" : "") } }

  init(repo: Repo, configuration: String, manifest: String = "Package.swift") throws {
    self.repo = repo
    let list = try repo.git([
      "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", ".",
      ":(exclude).build/",
    ])
    var files = [String: SourceEntry]()
    for raw in list.split(separator: "\0") {
      let name = String(raw)
      let components = name.split(separator: "/")
      guard !components.isEmpty, !name.hasPrefix("/"), !components.contains(".."),
        components.first != ".git" && components.first != ".build"
      else {
        throw Failure("Unsupported path in Git inventory.")
      }
      let url = repo.root.item(name)
      if !present(url) {
        if errno == ENOENT || errno == ENOTDIR { continue }  // Tracked deletion
        throw Failure("Cannot read \(name).")
      }
      guard url.resolvingSymlinksInPath().path == url.path, files[name] == nil else {
        throw Failure(
          "Ambiguous, conflicted or symbolic input \(name). Use the original build command.")
      }
      files[name] = try SourceEntry(url)
    }
    guard files[manifest] != nil else {
      throw Failure("\(manifest) must be visible to Git.")
    }
    self.files = files
    revision = digest(try json(files))
    var inputs = [String: String]()
    let env = ProcessInfo.processInfo.environment
    for name in [
      "DEVELOPER_DIR", "SDKROOT", "TOOLCHAINS", "SWIFT_EXEC", "CC", "CXX", "CFLAGS", "LDFLAGS",
      "MACOSX_DEPLOYMENT_TARGET", "SWIFTFLAGS", "SWIFT_DRIVER_SWIFT_FRONTEND_EXEC", "PATH",
    ] {
      inputs[name] = env[name] ?? ""
    }
    for (path, info) in files
    where path == "Package.resolved" || path == "Package.swift" || path.hasPrefix("Package@swift-")
      || path.hasPrefix(".swiftpm/") || path.hasSuffix("/Package.swift")
    {
      inputs["file:" + path] = info.hash
    }
    inputs["configuration"] = configuration
    self.context = digest(try json(inputs))
  }

  // A worker owns this private directory. Only the caller is read through Git.
  // Keep unmodified sources at exactly their prior paths and timestamps.
  func install(in destination: URL) throws -> Int {
    let manager = FileManager.default
    try directory(destination)
    var kept = Set<String>()
    var changed = 0
    func walk(_ dir: URL, _ prefix: String) throws {
      for name in try manager.contentsOfDirectory(atPath: dir.path) {
        let path = prefix + name
        let url = dir.item(name)
        var st = stat()
        guard lstat(url.path, &st) == 0 else {
          throw Failure("Cannot inspect managed path \(path).")
        }
        if path == ".build" {
          guard st.st_mode & S_IFMT == S_IFDIR else {
            throw Failure("Invalid SwiftPM scratch directory.")
          }
          continue
        }
        if st.st_mode & S_IFMT == S_IFDIR && files[path] == nil {
          try walk(url, path + "/")
          if try manager.contentsOfDirectory(atPath: url.path).isEmpty {
            try manager.removeItem(at: url)
          }
        } else if st.st_mode & S_IFMT == S_IFREG, let desired = files[path],
          try SourceEntry(url) == desired
        {
          kept.insert(path)
        } else {
          try manager.removeItem(at: url)
          if files[path] == nil { changed += 1 }
        }
      }
    }
    try walk(destination, "")
    for (name, info) in files where !kept.contains(name) {
      let source = repo.root.item(name)
      let target = destination.item(name)
      let bytes = try Data(contentsOf: source)
      guard digest(bytes) == info.hash else { throw ChangedDuringBuild() }
      try directory(target.deletingLastPathComponent())
      try bytes.write(to: target, options: .atomic)
      try manager.setAttributes(
        [.posixPermissions: info.executable ? 0o755 : 0o644], ofItemAtPath: target.path)
      changed += 1
    }
    return changed
  }
}

struct ChangedDuringBuild: Error, CustomStringConvertible {
  var description: String {
    "Worktree inputs changed while queued or running. The result was discarded. Retry on the new revision."
  }
}
