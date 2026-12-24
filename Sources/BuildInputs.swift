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
  let link: String?

  init(bytes: Data, executable: Bool) {
    self.hash = digest(bytes)
    self.executable = executable
    link = nil
  }

  init(_ path: String, _ st: stat, index: FileIndex, allowLinksInside root: URL? = nil) throws {
    if let root, st.st_mode & S_IFMT == S_IFLNK {
      let url = URL(fileURLWithPath: path, isDirectory: false)
      let target = try FileManager.default.destinationOfSymbolicLink(atPath: url.path)
      let dest = url.deletingLastPathComponent().item(target).standardizedFileURL
      let parent = root.path + "/"
      guard !target.hasPrefix("/"), dest.path.hasPrefix(parent),
        dest.resolvingSymlinksInPath().path.hasPrefix(parent),
        !String(dest.path.dropFirst(parent.count)).lowercased().split(separator: "/").contains(
          ".git")
      else { throw Failure("Symbolic link outside the managed repository at \(url.path).") }
      link = target
      executable = false
      hash = digest(Data(("link\0" + target).utf8))
      return
    }
    if st.st_mode & S_IFMT == S_IFLNK {
      throw Failure("Unsupported symbolic input at \(path).")
    }
    guard st.st_mode & S_IFMT == S_IFREG else {
      throw Failure("Unsupported submodule or special file at \(path).")
    }
    link = nil
    executable = st.st_mode & 0o111 != 0
    hash = try index.hash(path, st)
  }
}

struct BuildInputs {
  let repo: Repo
  let revision: String
  let context: String
  private let files: [String: SourceEntry]
  private let manifest: String
  private let codevisor: Bool
  private let index: FileIndex
  let configuration: String
  let indexFile: URL?
  var readCount: Int { index.reads }
  var closedPackage: Bool {
    guard !codevisor, manifest == "Package.swift",
      !files.keys.contains(where: {
        $0.hasPrefix("Package@") || $0.hasPrefix(".swiftpm/") || $0.hasSuffix("/Package.swift")
          || $0.hasPrefix("Plugins/")
          || (($0.hasPrefix("Sources/") || $0.hasPrefix("Tests/")) && !$0.hasSuffix(".swift"))
      }),
      let bytes = try? Data(contentsOf: repo.root.item(manifest)),
      digest(bytes) == files[manifest]?.hash,
      let shape = ManifestShape(bytes), !shape.hasExternalInputs,
      shape.text.range(of: #"\b(?:path|resources|plugins)\s*:"#, options: .regularExpression) == nil
    else { return false }
    return true
  }

  func verifyCurrent() throws {
    guard
      let now = try? BuildInputs(
        repo: repo, configuration: configuration, manifest: manifest, codevisor: codevisor,
        indexFile: indexFile, previous: index), now.revision == revision
    else { throw ChangedDuringBuild() }
  }
  var count: Int { files.count }
  var hashes: [String: String] { files.mapValues { $0.hash + ($0.executable ? "+" : "") } }

  init(
    repo: Repo, configuration: String, manifest: String = "Package.swift",
    codevisor: Bool = false, indexFile: URL? = nil, previous: FileIndex? = nil
  ) throws {
    self.repo = repo
    self.manifest = manifest
    self.codevisor = codevisor
    self.configuration = configuration
    self.indexFile = indexFile
    let index = FileIndex(at: indexFile, previous: previous)
    self.index = index
    let list = try repo.git([
      "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", ".",
      ":(exclude).build/",
    ])
    var names = list.split(separator: "\0").map(String.init)
    let viewer = "packages/swift/CodevisorUI/Sources/CodevisorUI/Resources/ModelViewer/viewer.js"
    if codevisor, present(repo.root.item(viewer)), !names.contains(viewer) { names.append(viewer) }
    var files = [String: SourceEntry]()
    let root = repo.root.path + "/"
    var parents = Set<String>()
    files.reserveCapacity(names.count)
    for name in names {
      if codevisor && name.hasPrefix(".repos/") { continue }
      guard !name.isEmpty, !name.hasPrefix("/"), files[name] == nil, !name.hasPrefix(".build/")
      else {
        throw Failure("Ambiguous, conflicted or unsupported path in Git inventory.")
      }
      // All inventory names originate from Git. Check physical parents once
      // per directory, before reading any file beneath them.
      let path = root + name
      if let slash = name.lastIndex(of: "/") {
        let parent = String(name[..<slash])
        if parents.insert(parent).inserted {
          var sub = root
          var missing = false
          for component in parent.split(separator: "/") {
            guard component != "..", component != ".", component.lowercased() != ".git" else {
              throw Failure("Unexpected source path.")
            }
            sub += component
            var info = stat()
            if lstat(sub, &info) != 0 {
              guard errno == ENOENT || errno == ENOTDIR else {
                throw Failure("Cannot inspect input parent.")
              }
              missing = true
              break
            }
            guard info.st_mode & S_IFMT != S_IFLNK else {
              throw Failure("Unexpected symbolic parent for \(name).")
            }
            sub += "/"
          }
          if missing {
            parents.remove(parent)
            continue
          }
        }
      }
      var st = stat()
      if lstat(path, &st) != 0 {
        if errno == ENOENT || errno == ENOTDIR { continue }
        throw Failure("Cannot read \(name).")
      }
      files[name] = try SourceEntry(
        path, st, index: index, allowLinksInside: codevisor ? repo.root : nil)
    }
    guard let source = files[manifest], source.link == nil else {
      throw Failure("\(manifest) must be visible to Git.")
    }
    self.files = files
    var bytes = Data()
    bytes.reserveCapacity(files.count * 140)
    for path in files.keys.sorted() {
      guard let entry = files[path] else { continue }
      bytes.append(contentsOf: path.utf8)
      bytes.append(0)
      bytes.append(entry.link == nil ? (entry.executable ? 1 : 0) : 2)
      bytes.append(contentsOf: entry.hash.utf8)
    }
    revision = digest(bytes)
    index.save()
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
      || path.hasSuffix("/Package.resolved")
    {
      inputs["file:" + path] = info.hash
    }
    inputs["configuration"] = configuration
    context = digest(try json(inputs))
  }

  func installChecked(
    in directory: URL, selection: TestPlan?, package: String = "", cache: GraphCache? = nil
  ) throws -> Int {
    let changed = try install(in: directory, selection: selection)
    if let selection {
      do {
        try selection.verify(
          in: package.isEmpty ? directory : directory.item(package), cache: cache)
        note("[peckish] \(selection.summary)")
      } catch {
        try requireActiveBuild()
        // Never report partial coverage when SwiftPM rejects the projection.
        note(
          "[peckish] \(selection.totalTests)/\(selection.totalTests) test targets · using original manifest after selection verification failed"
        )
        return changed + (try install(in: directory))
      }
    }
    return changed
  }

  // Preserve unchanged timestamps at the worker's stable absolute path. Never
  // follow links when removing old files. Only the managed copy is written.
  func install(in destination: URL, selection: TestPlan? = nil) throws -> Int {
    let manager = FileManager.default
    try directory(destination)
    let outputIndex = FileIndex(
      at: destination.deletingLastPathComponent().item("managed-files.index"))
    var desired = files
    var override: Data?
    if let selection, selection.partial, let original = files[manifest] {
      let bytes = try Data(contentsOf: repo.root.item(manifest))
      guard digest(bytes) == original.hash else { throw ChangedDuringBuild() }
      let projected = try selection.manifest(bytes)
      desired[manifest] = SourceEntry(bytes: projected, executable: original.executable)
      override = projected
    }
    let preserved: Set<String> =
      codevisor
      ? [
        ".git", "packages/swift/.build", "packages/net/native", "packages/net/target",
        "packages/swift/CodevisorNet/Sources/CodevisorNet/Generated", "packages/swift/Frameworks",
        "node_modules", "tmp", ".turbo",
      ] : [".build"]
    if codevisor {
      for path in desired.keys {
        guard !preserved.contains(where: { path == $0 || path.hasPrefix($0 + "/") })
        else { throw Failure("Tracked input collides with a generated directory at \(path).") }
      }
    }
    var kept = Set<String>()
    var changed = 0
    func walk(_ dir: String, _ prefix: String) throws -> Bool {
      var populated = false
      for name in try manager.contentsOfDirectory(atPath: dir) {
        let path = prefix + name
        let url = dir + "/" + name
        var st = stat()
        guard lstat(url, &st) == 0 else { throw Failure("Cannot inspect managed path \(path).") }
        let kind = st.st_mode & S_IFMT
        if preserved.contains(path) {
          guard kind == S_IFDIR else {
            throw Failure("Invalid managed build directory at \(path).")
          }
          populated = true
        } else if kind == S_IFDIR && desired[path] == nil {
          if try walk(url, path + "/") {
            populated = true
          } else {
            try manager.removeItem(atPath: url)
          }
        } else if let target = desired[path],
          (kind == S_IFREG && target.link == nil
            && (try? SourceEntry(url, st, index: outputIndex)) == target)
            || (kind == S_IFLNK && target.link != nil
              && (try? manager.destinationOfSymbolicLink(atPath: url)) == target.link)
        {
          kept.insert(path)
          populated = true
        } else {
          try manager.removeItem(atPath: url)
          if desired[path] == nil { changed += 1 }
        }
      }
      return populated
    }
    _ = try walk(destination.path, "")
    for (name, info) in desired where !kept.contains(name) {
      let source = repo.root.item(name)
      let target = destination.item(name)
      try directory(target.deletingLastPathComponent())
      if let link = info.link {
        try manager.createSymbolicLink(atPath: target.path, withDestinationPath: link)
      } else {
        let bytes: Data
        if name == manifest, let override {
          bytes = override
        } else {
          bytes = try Data(contentsOf: source)
        }
        guard digest(bytes) == info.hash else { throw ChangedDuringBuild() }
        try bytes.write(to: target, options: .atomic)
        try manager.setAttributes(
          [.posixPermissions: info.executable ? 0o755 : 0o644], ofItemAtPath: target.path)
        try outputIndex.record(target.path, hash: info.hash)
      }
      changed += 1
    }
    outputIndex.save()
    note(
      "[peckish] Inputs · \(count) entries · \(readCount) source reads · \(outputIndex.reads) worker reads · \(changed) updates"
    )
    return changed
  }
}

struct ChangedDuringBuild: Error, CustomStringConvertible {
  var description: String {
    "Worktree inputs changed while queued or running. The result was discarded. Retry on the new revision."
  }
}
