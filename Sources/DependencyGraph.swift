import Darwin
import Foundation

struct SourceDelta: Equatable {
  let base: String
  let paths: [String]
  let head: String
  private let submission: String

  init(repo: Repo, ref: String, watch: Bool = false) throws {
    guard !ref.isEmpty, !ref.hasPrefix("-"), !ref.contains("\0") else {
      throw Failure("Specify a Git revision after --base.")
    }
    head = try repo.head()
    base =
      try ref == "HEAD"
      ? head : repo.git(["merge-base", ref, head]).trimmingCharacters(in: .newlines)
    let changed = try repo.git([
      "diff", "--relative", "--name-only", "--no-renames", "-z", base, "--", ".",
    ])
    let extra = try repo.git(["ls-files", "--others", "--exclude-standard", "-z", "--", "."])
    paths = Set((changed + extra).split(separator: "\0").map(String.init)).sorted()
    // Capture only the dirty portion before entering a worker queue. The
    // full content inventory is taken under the machine reservation.
    var fingerprint = [String: String]()
    if watch {
      for path in paths {
        let file = repo.root.item(path)
        var st = stat()
        if lstat(file.path, &st) != 0 {
          guard errno == ENOENT || errno == ENOTDIR else {
            throw Failure("Cannot inspect queued input \(path).")
          }
          fingerprint[path] = "missing"
        } else if st.st_mode & S_IFMT == S_IFREG {
          guard
            file.deletingLastPathComponent().resolvingSymlinksInPath().path
              == file.deletingLastPathComponent().path
          else { throw ChangedDuringBuild() }
          fingerprint[path] = String(st.st_mode) + digest(try Data(contentsOf: file))
        } else if st.st_mode & S_IFMT == S_IFLNK {
          fingerprint[path] = try FileManager.default.destinationOfSymbolicLink(atPath: file.path)
        } else {
          fingerprint[path] = String(st.st_mode)
        }
      }
    }
    submission = digest(try json(fingerprint))
  }
}

struct TestPlan: Codable {
  let base: String
  let files: [String]
  let changedTargets: [String]
  let tests: [String]
  let buildTargets: [String]
  let removedProducts: [String]
  let totalTests: Int
  let reason: String
  var partial: Bool { tests.count < totalTests && !tests.isEmpty }
  var summary: String {
    let names = partial ? tests.joined(separator: ", ") : reason
    return "\(tests.count)/\(totalTests) test targets · \(names)"
  }

  // A private worker builds a projection of the original PackageDescription.
  // Keep every setting, resource and external dependency of the selected targets.
  // Only used on the stable worker, never in the caller's checkout.
  func manifest(_ original: Data) throws -> Data {
    guard partial else { return original }
    guard let text = String(data: original, encoding: .utf8),
      text.range(
        of: #"\b(?:let|var)\s+package(?:\s*:\s*Package)?\s*=\s*Package\s*\("#,
        options: .regularExpression) != nil
    else { throw Failure("Cannot project this manifest. Use the complete test suite.") }
    return original + (try projectionSuffix())
  }

  func projectionSuffix() throws -> Data {
    let names = String(decoding: try json(buildTargets), as: UTF8.self)
    let products = String(decoding: try json(removedProducts), as: UTF8.self)
    return Data(
      ("""

      // Peckish private test selection.
      do {
        let retained: Set<String> = \(names)
        package.targets.removeAll { !retained.contains($0.name) }
        let excludedProducts: Set<String> = \(products)
        package.products.removeAll { excludedProducts.contains($0.name) }
      }

      """).utf8)
  }

  func verify(in package: URL, cache: GraphCache? = nil) throws {
    guard partial else { return }
    let dump = try DependencyGraph.read(at: package, cache: cache, projection: self).targets
    guard Set(dump.map(\.name)) == Set(buildTargets),
      Set(dump.filter { $0.type == "test" }.map(\.name)) == Set(tests)
    else { throw Failure("SwiftPM did not load the planned test selection.") }
  }
}

struct DependencyGraph {
  struct Target {
    let name: String
    let type: String
    let path: String?
    let exclude: [String]
    let deps: Set<String>
    let supported: Bool
  }

  static func read(at package: URL, cache: GraphCache? = nil, projection: TestPlan? = nil) throws
    -> (targets: [Target], products: [String: [String]])
  {
    func evaluate() throws -> Data {
      // Avoid holding the caller's SwiftPM lock or creating a local .build
      // while reading a graph for a worker in another directory.
      let scratch = FileManager.default.temporaryDirectory.item(
        "peckish-graph-" + UUID().uuidString)
      try directory(scratch)
      defer { try? FileManager.default.removeItem(at: scratch) }
      return try command(
        "/usr/bin/xcrun",
        ["swift", "package", "--scratch-path", scratch.path, "dump-package"], at: package)
    }
    let bytes = try cache?.dump(at: package, projection: projection, load: evaluate) ?? evaluate()
    guard let data = try JSONSerialization.jsonObject(with: bytes) as? [String: Any],
      let raw = data["targets"] as? [[String: Any]]
    else { throw Failure("SwiftPM returned no package graph.") }
    let names = Set(raw.compactMap { $0["name"] as? String })
    guard names.count == raw.count else { throw Failure("Invalid SwiftPM target names.") }
    var products = [String: [String]]()
    for item in data["products"] as? [[String: Any]] ?? [] {
      guard let name = item["name"] as? String, let members = item["targets"] as? [String] else {
        throw Failure("Unexpected SwiftPM product definition.")
      }
      products[name] = members
    }
    let nodes = try raw.map { item in
      guard let name = item["name"] as? String, let type = item["type"] as? String else {
        throw Failure("Invalid SwiftPM target.")
      }
      var deps = Set<String>()
      var supported =
        ["regular", "test", "executable", "system", "binary"].contains(type)
        && (item["pluginUsages"] as? [Any] ?? []).isEmpty
        && name.range(of: #"^[a-zA-Z0-9_.+-]+$"#, options: .regularExpression) != nil
      for edge in item["dependencies"] as? [[String: Any]] ?? [] {
        if edge["product"] != nil { continue }  // External package product.
        guard let args = (edge["byName"] ?? edge["target"]) as? [Any],
          let child = args.first as? String
        else {
          supported = false
          continue
        }
        if names.contains(child) {
          deps.insert(child)
        } else if edge["target"] != nil {
          supported = false
        }
      }
      return Target(
        name: name, type: type, path: item["path"] as? String,
        exclude: item["exclude"] as? [String] ?? [], deps: deps, supported: supported)
    }
    return (nodes, products)
  }

  static func plan(
    repo: Repo, prefix: String, delta: SourceDelta, full: Bool = false, cache: GraphCache? = nil
  ) throws
    -> TestPlan
  {
    let package = prefix.isEmpty ? repo.root : repo.root.item(prefix)
    let (targets, products) = try read(at: package, cache: cache)
    let tests = targets.filter { $0.type == "test" }.map(\.name).sorted()
    let deps = Dictionary(uniqueKeysWithValues: targets.map { ($0.name, $0.deps) })
    var owners = Set<String>()
    func fallback(_ reason: String) -> TestPlan {
      TestPlan(
        base: delta.base, files: delta.paths, changedTargets: owners.sorted(),
        tests: tests, buildTargets: deps.keys.sorted(), removedProducts: [],
        totalTests: tests.count, reason: reason)
    }
    if full { return fallback("full suite requested") }
    guard !delta.paths.isEmpty else { return fallback("no changes against the base") }
    guard targets.allSatisfy(\.supported) else { return fallback("custom targets or plugins") }
    guard let manifest = try? String(contentsOf: package.item("Package.swift"), encoding: .utf8),
      manifest.range(
        of: #"\b(?:let|var)\s+package(?:\s*:\s*Package)?\s*=\s*Package\s*\("#,
        options: .regularExpression) != nil
    else { return fallback("custom package manifest") }
    if try FileManager.default.contentsOfDirectory(atPath: package.path)
      .contains(where: { $0.hasPrefix("Package@swift-") && $0.hasSuffix(".swift") })
    {
      return fallback("versioned package manifest")
    }

    struct Root {
      let prefix: String
      let target: Target
    }
    var roots = [Root]()
    let parent = repo.root.path + "/"
    for target in targets where target.type != "binary" {
      let conventional = (target.type == "test" ? "Tests/" : "Sources/") + target.name
      let source = package.item(target.path ?? conventional).standardizedFileURL
      let physical = source.resolvingSymlinksInPath()
      guard source.path.hasPrefix(parent), physical.path.hasPrefix(parent),
        source.path != package.path, present(source)
      else { return fallback("nonstandard source directory for " + target.name) }
      for path in Set([source.path, physical.path]) {
        roots.append(Root(prefix: String(path.dropFirst(parent.count)) + "/", target: target))
      }
    }
    for file in delta.paths {
      let hits = roots.filter { entry in
        guard file.hasPrefix(entry.prefix) else { return false }
        let rest = String(file.dropFirst(entry.prefix.count))
        return !entry.target.exclude.contains { rest == $0 || rest.hasPrefix($0 + "/") }
      }
      // Nested paths can belong to both targets through resources or
      // explicit sources. Only an explicit exclusion resolves that ambiguity.
      let names = Set(hits.map { $0.target.name })
      guard names.count == 1, let owner = names.first else {
        return fallback("shared or unowned input " + file)
      }
      owners.insert(owner)
    }
    func reachable(_ root: String) -> Set<String> {
      var result = Set<String>()
      var pending = [root]
      while let item = pending.popLast() {
        if result.insert(item).inserted { pending += deps[item] ?? [] }
      }
      return result
    }
    var needed = Set<String>()
    var selected = [String]()
    for test in tests {
      let includes = reachable(test)
      if !includes.isDisjoint(with: owners) {
        needed.formUnion(includes)
        selected.append(test)
      }
    }
    guard owners.isSubset(of: needed), !selected.isEmpty else {
      return fallback("a changed target has no declared test coverage")
    }
    guard selected.count < tests.count else { return fallback("all bundles depend on the edit") }
    return TestPlan(
      base: delta.base, files: delta.paths, changedTargets: owners.sorted(),
      tests: selected, buildTargets: needed.sorted(),
      removedProducts: products.filter { !needed.isSuperset(of: $0.value) }.keys.sorted(),
      totalTests: tests.count,
      reason: "test targets reachable from the changed inputs")
  }
}
