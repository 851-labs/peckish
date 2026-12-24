import Darwin
import Foundation

/// An action key identifies the requested inputs. Its value is the digest of
/// the actual product tree. Store only validated successes. Exports are fresh
/// copies, never links to files that another client may modify.
struct ProductsCache {
  let root: URL
  let inputs: BuildInputs
  let keep: Int
  let key: String
  private var actions: URL { root.item("actions") }
  private var blobs: URL { root.item("blobs") }
  private var pointer: URL { actions.item(key) }

  init?(at base: URL, inputs: BuildInputs, request: BuildRequest, compiler: Toolchain) throws {
    // Only bypass SwiftPM for closed Swift packages. For packages with
    // plugins, external dependencies, C headers or dynamic manifests let
    // SwiftPM validate the complete incremental state instead.
    guard request.action == "build", request.xcode == nil,
      !request.swiftArguments.contains("--target"),
      ProcessInfo.processInfo.environment["PECKISH_ARTIFACTS"] != "off",
      inputs.closedPackage
    else { return nil }
    self.root = base.item("products-cas")
    self.inputs = inputs
    self.keep = request.keep
    let env = ProcessInfo.processInfo.environment.filter { key, _ in
      !["PWD", "OLDPWD", "SHLVL", "_", "TERM_SESSION_ID", "TERM_PROGRAM", "TERM", "TMPDIR"]
        .contains(key)
        && !key.hasPrefix("PECKISH_")
    }
    let parameters = [
      "products-v1", inputs.revision, inputs.context, compiler.key,
      digest(try json(env)), digest(try json(request.arguments(compiler.caching))),
    ]
    self.key = digest(try json(parameters))
    try directory(root)
    try directory(actions)
    try directory(blobs)
  }

  private struct Leaf: Codable {
    let mode: UInt16
    let content: String
  }
  private struct Reference: Codable {
    let action: String
    let tree: String
    let checksum: String
    init(action: String, tree: String) {
      self.action = action
      self.tree = tree
      checksum = digest(Data((action + "-" + tree).utf8))
    }
  }
  private func tree(_ base: URL) throws -> String {
    var files = [String: Leaf]()
    func visit(_ path: URL, _ name: String) throws {
      var st = stat()
      guard lstat(path.path, &st) == 0, st.st_uid == getuid(), st.st_mode & 0o7000 == 0 else {
        throw Failure("Invalid product metadata.")
      }
      let mode = st.st_mode
      switch mode & S_IFMT {
      case S_IFREG:
        let hash = digest(try Data(contentsOf: path, options: .mappedIfSafe))
        files[name] = Leaf(mode: mode, content: hash)
      case S_IFDIR:
        files[name] = Leaf(mode: mode, content: "")
        for child in try FileManager.default.contentsOfDirectory(atPath: path.path) {
          try visit(path.item(child), name + "/" + child)
        }
      case S_IFLNK:
        let link = try FileManager.default.destinationOfSymbolicLink(atPath: path.path)
        guard !name.isEmpty, !link.hasPrefix("/"),
          path.resolvingSymlinksInPath().path.hasPrefix(base.path + "/")
        else {
          throw Failure("Nonportable link in build products.")
        }
        files[name] = Leaf(mode: mode, content: link)
      default: throw Failure("Nonportable build product.")
      }
    }
    try visit(base, "")
    guard files.count > 1 else { throw Failure("Empty build tree.") }
    return digest(try json(files))
  }

  private func value(_ pointer: URL) -> String? {
    guard let data = try? Data(contentsOf: pointer),
      let ref = try? JSONDecoder().decode(Reference.self, from: data),
      ref.action == pointer.lastPathComponent,
      ref.tree.utf8.count == 64, ref.tree.allSatisfy({ $0.isHexDigit }),
      ref.checksum == Reference(action: ref.action, tree: ref.tree).checksum
    else { return nil }
    return ref.tree
  }

  func restore(_ export: (URL) throws -> Void) throws -> Bool {
    guard let id = value(pointer) else { return false }
    return try locked(root.item("objects.lock")) {
      let bin = blobs.item(id)
      guard value(pointer) == id, (try? tree(bin)) == id else {
        try? FileManager.default.removeItem(at: pointer)
        note("[peckish] Artifact invalid · rebuilding")
        return false
      }
      try inputs.verifyCurrent()
      try export(bin)
      try? FileManager.default.setAttributes(
        [.modificationDate: Date()], ofItemAtPath: pointer.path)
      note("[peckish] Artifact hit · \(key.prefix(12)) → \(id.prefix(12)) · no compiler launched")
      return true
    }
  }

  func save(_ exported: URL) {
    let fm = FileManager.default
    let tmp = root.item("new-" + UUID().uuidString)
    defer { if present(tmp) { try? fm.removeItem(at: tmp) } }
    do {
      guard copyBuildTree(exported, tmp) else {
        throw Failure("Cannot clone the product directory.")
      }
      let id = try tree(tmp)
      try locked(root.item("objects.lock")) {
        let bin = blobs.item(id)
        if present(bin), (try? tree(bin)) != id { try fm.removeItem(at: bin) }
        if !present(bin) { try fm.moveItem(at: tmp, to: bin) }
        try json(Reference(action: key, tree: id)).write(to: pointer, options: .atomic)
        // Bound both action history and orphaned objects under the same
        // short-lived lock. Publication occurs only after all files exist.
        let records = try fm.contentsOfDirectory(
          at: actions, includingPropertiesForKeys: [.contentModificationDateKey]
        )
        .compactMap { url -> (URL, Date, String)? in
          guard let id = value(url),
            let d = try? url.resourceValues(forKeys: [.contentModificationDateKey])
              .contentModificationDate
          else { return nil }
          return (url, d, id)
        }.sorted { $0.1 > $1.1 }
        for item in records.dropFirst(keep) { try? fm.removeItem(at: item.0) }
        let live = Set(records.prefix(keep).map { $0.2 })
        for name in try fm.contentsOfDirectory(atPath: blobs.path)
        where name.count == 64 && !live.contains(name) {
          try? fm.removeItem(at: blobs.item(name))
        }
      }
      note("[peckish] Artifact stored · \(key.prefix(12)) → \(id.prefix(12))")
    } catch { note("[peckish] Artifact not stored · \(error)") }
  }
}

func singleProducer<T>(_ root: URL, _ key: String, _ body: () throws -> T) throws -> T {
  let directoryURL = root.item("flights")
  try directory(directoryURL)
  // Keep flock files so a waiter can never lock an unlinked inode. Stripes
  // bound their count. A collision can serialize, never return wrong data.
  let start = timeMS()
  return try locked(directoryURL.item(String(key.prefix(5)) + ".lock")) {
    let waited = timeMS() - start
    if waited >= 40 {
      note("[peckish] Joined identical work queue · \(key.prefix(12)) · waited \(waited) ms")
    }
    return try body()
  }
}
