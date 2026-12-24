import Darwin
import Foundation

// A recursive clonefile of thousands of freshly written files can stall for
// seconds. copyfile walks the tree and clones each eligible file separately.
// It preserves timestamps and symlinks and falls back to physical copies.
private func copyBuildTree(_ src: URL, _ dst: URL) -> Bool {
  let flags = copyfile_flags_t(
    COPYFILE_RECURSIVE | COPYFILE_CLONE | COPYFILE_ALL | COPYFILE_NOFOLLOW | COPYFILE_EXCL)
  return copyfile(src.path, dst.path, nil, flags) == 0
}

func locked<T>(_ url: URL, _ block: () throws -> T) throws -> T {
  let fd = open(url.path, O_CREAT | O_RDWR | O_CLOEXEC | O_NOFOLLOW, 0o600)
  guard fd >= 0 else { throw Failure("Cannot open build lock at \(url.path).") }
  defer { close(fd) }
  var reported = false
  while flock(fd, LOCK_EX | LOCK_NB) != 0 {
    guard errno == EWOULDBLOCK || errno == EINTR else {
      throw Failure("Cannot acquire build lock.")
    }
    try requireActiveBuild()
    if !reported && url.lastPathComponent.hasPrefix("worker-") {
      note(
        "[peckish] Queued for \(url.deletingPathExtension().lastPathComponent). Waiting for the current job."
      )
      reported = true
    }
    usleep(50_000)
  }
  try requireActiveBuild()
  return try block()
}

private struct BuildState: Codable {
  let context: String
  let revision: String
  let finishedAt: Double
  let action: String
  let shareable: Bool?
  let hashes: [String: String]?
}

private struct Lane {
  let number: Int
  let root: URL
  var name: String { "worker-\(number)" }
  var dir: URL { root.item(name) }
  var lock: URL { root.item(name + ".lock") }
  var live: URL { dir.item("active") }
  var status: String {
    let fd = open(lock.path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW)
    if fd >= 0 {
      defer { close(fd) }
      if flock(fd, LOCK_SH | LOCK_NB) != 0 { return "running" }
    }
    return present(live) ? "check interrupted build" : "idle"
  }
  var project: URL { live.item("Package") }
  var stored: URL { dir.item("saved") }
  func state(_ id: String) -> URL { stored.item(id) }
  func states() throws -> [(id: String, info: BuildState)] {
    try directory(stored)
    var found: [(id: String, info: BuildState)] = []
    for id in try FileManager.default.contentsOfDirectory(atPath: stored.path) {
      guard id == "seed" || (id.count == 32 && id.allSatisfy({ $0.isHexDigit })) else { continue }
      if let data = try? Data(contentsOf: state(id).item("receipt.json")),
        let info = try? JSONDecoder().decode(BuildState.self, from: data)
      {
        found.append((id, info))
      }
    }
    return found.sorted { $0.info.finishedAt > $1.info.finishedAt }
  }

  // All copies are materialized at the same absolute path for compilation.
  // Rename for a returning worktree. APFS clone for the first visit.
  func restore(_ id: String, context: String, inputs: BuildInputs) throws -> String {
    let revision = inputs.revision
    let fm = FileManager.default
    try directory(dir)
    guard !present(live) else {
      throw Failure(
        "An interrupted worker left \(live.path). Check that its compiler exited before moving that directory aside."
      )
    }
    let known = try states()
    let candidates = known.filter {
      $0.info.context == context && $0.id != id && $0.info.shareable != false
    }
    let exact = candidates.first(where: { $0.info.revision == revision })
    // If several previously divergent agents now request one snapshot,
    // use an already-built copy even when the agent has an older private state.
    if let own = known.first(where: { $0.id == id && $0.info.context == context }),
      own.info.revision == revision || exact == nil
    {
      try fm.moveItem(at: state(id), to: live)
      return own.info.revision == revision ? "resume-unchanged" : "resume"
    }
    let current = inputs.hashes
    func distance(_ record: BuildState) -> Int {
      if record.revision == revision { return 0 }
      guard let previous = record.hashes else { return Int.max / 4 }
      let same = current.reduce(into: 0) { n, entry in
        if previous[entry.key] == entry.value { n += 1 }
      }
      return current.count + previous.count - 2 * same
    }
    // A similarity estimate only selects starting state. SwiftPM and the Swift
    // driver still decide which files and dependents have to be recompiled.
    let best =
      exact
      ?? candidates.min {
        let a = distance($0.info)
        let b = distance($1.info)
        return a == b ? ($0.id == "seed" && $1.id != "seed") : a < b
      }
    if let best {
      if copyBuildTree(state(best.id), live) {
        return best.info.revision == revision ? "clone-identical" : "clone"
      }
      let code = errno
      if present(live) { try fm.removeItem(at: live) }
      note(
        "[peckish] Cannot clone this volume (\(String(cString:strerror(code)))). Starting with a fresh build."
      )
    }
    try directory(live)
    return "cold"
  }

  func save(
    _ id: String, context: String, inputs: BuildInputs, request: BuildRequest, success: Bool
  ) throws {
    let fm = FileManager.default
    let receipt = BuildState(
      context: context, revision: inputs.revision, finishedAt: Date().timeIntervalSince1970,
      action: request.action, shareable: success, hashes: inputs.hashes)
    try json(receipt).write(to: live.item("receipt.json"), options: .atomic)
    if present(state(id)) { try fm.removeItem(at: state(id)) }
    try fm.moveItem(at: live, to: state(id))
    for expired in try states().filter({ $0.id != "seed" }).dropFirst(request.keep) {
      try fm.removeItem(at: state(expired.id))
    }
  }
}

struct BuildPool {
  let request: BuildRequest
  let repo: Repo
  let root: URL
  private let agent: String
  private var published: URL {
    root.item("products").item(agent).item(request.configuration)
  }

  init(_ request: BuildRequest) throws {
    self.request = request
    let repo = try Repo(
      requirePackage: !["pool", "plan", "codevisor"].contains(request.action)
        && request.xcode == nil)
    self.repo = repo
    self.agent = String(
      digest(Data((repo.root.path + (request.xcode?.scope ?? "")).utf8)).prefix(32))
    let common = try repo.git(["rev-parse", "--path-format=absolute", "--git-common-dir"])
      .trimmingCharacters(in: .newlines)
    let home: URL
    if let explicit = ProcessInfo.processInfo.environment["PECKISH_HOME"] {
      guard explicit.hasPrefix("/") else { throw Failure("PECKISH_HOME must be an absolute path.") }
      home = URL(fileURLWithPath: explicit, isDirectory: true).standardizedFileURL
        .resolvingSymlinksInPath()
      guard home.path != repo.root.path, !home.path.hasPrefix(repo.root.path + "/") else {
        throw Failure(
          "Place PECKISH_HOME outside your package and use the same location in all worktrees.")
      }
    } else {
      home = URL(fileURLWithPath: common, isDirectory: true).item("peckish")
    }
    root = home.item("v1").item(repo.key)
    try directory(root)
  }

  private var lanes: [Lane] { (1...request.lanes).map { Lane(number: $0, root: root) } }

  private func select() throws -> Lane {
    try locked(root.item("routing.lock")) {
      let routes = root.item("routes")
      try directory(routes)
      let pinned = routes.item(agent)
      let counter = routes.item("next")
      func integer(_ url: URL) -> Int? {
        guard let data = try? String(contentsOf: url, encoding: .utf8) else { return nil }
        return Int(data)
      }
      let workers = lanes
      if let pin = integer(pinned), workers.indices.contains(pin) { return workers[pin] }
      let chosen = max(0, integer(counter) ?? 0) % workers.count
      try Data(String((chosen + 1) % workers.count).utf8).write(to: counter, options: .atomic)
      try Data(String(chosen).utf8).write(to: pinned, options: .atomic)
      return workers[chosen]
    }
  }

  // Prefer the exact worktree when it was the last successful client on an
  // idle worker. For a new checkout, try a warm worker before an empty one.
  // Try every worker before waiting so a long test cannot block a free slot.
  private func codevisorWorkers() -> [Lane] {
    var own = [Lane]()
    var warm = [Lane]()
    var empty = [Lane]()
    for lane in lanes {
      let state = lane.dir.item("codevisor")
      guard present(state.item("context")) else {
        empty.append(lane)
        continue
      }
      if (try? String(contentsOf: state.item("last-worktree"), encoding: .utf8)) == agent {
        own.append(lane)
      } else {
        warm.append(lane)
      }
    }
    return own + warm + empty
  }

  private func withCodevisorWorker(_ body: (Lane) throws -> Int32) throws -> Int32 {
    let (lane, fd) = try locked(root.item("codevisor-routing.lock")) { () throws -> (Lane, Int32) in
      let workers = codevisorWorkers()
      var reported = false
      while true {
        try requireActiveBuild()
        for lane in workers {
          let fd = open(lane.lock.path, O_CREAT | O_RDWR | O_CLOEXEC | O_NOFOLLOW, 0o600)
          guard fd >= 0 else { throw Failure("Cannot open \(lane.name) lock.") }
          if flock(fd, LOCK_EX | LOCK_NB) == 0 { return (lane, fd) }
          let reason = errno
          close(fd)
          guard reason == EWOULDBLOCK || reason == EINTR else {
            throw Failure("Cannot reserve a build worker.")
          }
        }
        if !reported {
          note("[peckish] Queued for worker availability.")
          reported = true
        }
        usleep(50_000)
      }
    }
    defer { close(fd) }
    try requireActiveBuild()
    note("[peckish] Worker acquired · \(lane.name) · \(timeMS()) ms since launch")
    return try body(lane)
  }

  // Export the complete product directory to preserve relative resources
  // for runnable SwiftPM executables. A later job cannot mutate this copy.
  private func publish(_ project: URL) throws {
    // Git can spell a temp root as /private/var while Foundation returns /var
    // after resolving .build/debug. Canonicalize both sides of the containment
    // check, but keep .build itself inside this worker's project.
    let scratch = project.resolvingSymlinksInPath().item(".build")
    var bin = scratch.item(request.configuration).resolvingSymlinksInPath()
    if !present(bin) {
      let path = try command(
        "/usr/bin/xcrun", ["swift", "build", "--show-bin-path", "-c", request.configuration],
        at: project)
      bin = URL(
        fileURLWithPath: String(decoding: path, as: UTF8.self).trimmingCharacters(in: .newlines)
      ).resolvingSymlinksInPath()
    }
    guard bin.path.hasPrefix(scratch.path + "/"), present(bin) else {
      throw Failure("Expected SwiftPM build products under \(scratch.path), got \(bin.path).")
    }
    try export(bin)
  }

  private func export(_ bin: URL) throws {
    let fm = FileManager.default
    try directory(published.deletingLastPathComponent())
    let incoming = published.deletingLastPathComponent().item("tmp-" + UUID().uuidString)
    defer { if present(incoming) { try? fm.removeItem(at: incoming) } }
    if !copyBuildTree(bin, incoming) {
      if present(incoming) { try fm.removeItem(at: incoming) }
      try fm.copyItem(at: bin, to: incoming)
    }
    if present(published) {
      guard
        renameatx_np(AT_FDCWD, incoming.path, AT_FDCWD, published.path, UInt32(RENAME_SWAP)) == 0
      else {
        throw Failure("Cannot atomically publish build products.")
      }
    } else {
      try fm.moveItem(at: incoming, to: published)
    }
    note("[peckish] Products \(published.path)")
  }

  private func perform(_ lane: Lane, id: String, inputs: BuildInputs, compiler: Toolchain) throws
    -> Int32
  {
    try locked(lane.lock) {
      try MachineScheduler().withBudget(request.jobs, label: "SwiftPM " + request.action) {
        let start = timeMS()
        let generation = inputs.context + "-" + compiler.key
        if start > 500 {
          guard let current = try? BuildInputs(repo: repo, configuration: request.configuration),
            current.revision == inputs.revision
          else { throw ChangedDuringBuild() }
        }
        let strategy = try lane.restore(id, context: generation, inputs: inputs)
        var committed = false
        defer {
          if !committed && present(lane.live) { try? FileManager.default.removeItem(at: lane.live) }
        }
        let plan =
          try request.affected
          ? DependencyGraph.plan(
            repo: repo, prefix: "", delta: SourceDelta(repo: repo, ref: request.base))
          : nil
        let changed = try inputs.installChecked(in: lane.project, selection: plan)
        let ready = timeMS()
        try requireActiveBuild()
        let origin: String
        switch strategy {
        case "cold": origin = "starting a fresh build"
        case "clone-identical": origin = "starting from a saved build with matching inputs"
        case "clone": origin = "starting from a similar saved build"
        case "resume-unchanged": origin = "continuing this worktree’s build with unchanged inputs"
        default: origin = "continuing this worktree’s build"
        }
        let files = changed == 1 ? "file" : "files"
        note("[peckish] \(lane.name) · \(origin) · \(changed) \(files) updated")
        if request.verbose {
          let cache = compiler.caching.isEmpty ? "incremental" : "incremental+CAS"
          note(
            "[peckish] \(strategy) · \(cache) · \(inputs.count) inputs · \(inputs.revision.prefix(12)) · wait+scan \(start) ms · setup \(ready-start) ms"
          )
        }
        let code = try runBuild(request.arguments(compiler.caching), in: lane.project)
        guard code == 0 else {
          // Keep failed attempts private to this worktree. Never seed another job
          // with a failed result. Abnormal termination discards the live copy.
          if code > 0 && code < 128, id != "seed" {
            try lane.save(id, context: generation, inputs: inputs, request: request, success: false)
            committed = true
          }
          return code
        }
        guard let now = try? BuildInputs(repo: repo, configuration: request.configuration),
          now.revision == inputs.revision
        else { throw ChangedDuringBuild() }
        if request.action == "build" { try publish(lane.project) }
        try lane.save(id, context: generation, inputs: inputs, request: request, success: true)
        committed = true
        note(
          "[peckish] \(request.action) finished · \(timeMS()-ready) ms including SwiftPM · total \(timeMS()) ms"
        )
        return 0
      }
    }
  }

  private func native(_ selection: XcodeSelection, inputs: BuildInputs, lane: Lane) throws -> Int32
  {
    try locked(lane.lock) {
      let state = root.item("xcode").item(agent).item(request.configuration)
      func validate() throws {
        guard
          let current = try? BuildInputs(
            repo: repo, configuration: request.configuration, manifest: selection.manifest),
          current.revision == inputs.revision
        else { throw ChangedDuringBuild() }
      }
      try validate()
      let start = timeMS()
      note("[peckish] \(lane.name) · wait+scan \(start) ms · worktree-specific DerivedData")
      let code = try MachineScheduler().withBudget(request.jobs, label: "Xcode " + request.action) {
        try selection.run(request, at: repo.root, root: root, state: state)
      }
      if code != 0 { return code }
      try validate()
      if request.action == "build" {
        let bin = state.item("DerivedData/Build/Products").item(request.configuration.capitalized)
        guard present(bin) else {
          throw Failure("Expected the default macOS Xcode products directory at \(bin.path).")
        }
        try export(bin)
      }
      note(
        "[peckish] \(request.action) finished · \(timeMS() - start) ms including Xcode · total \(timeMS()) ms"
      )
      return 0
    }
  }

  func run() throws -> Int32 {
    if request.action == "products" {
      guard present(published) else {
        throw Failure("No exported products yet. Run peckish build first.")
      }
      print(published.path)
      return 0
    }
    if request.action == "pool" {
      print("Cache \(root.path)")
      try MachineScheduler().report()
      for lane in lanes {
        let n = try lane.states().count
        let label = n == 1 ? "build" : "builds"
        let cv =
          present(lane.dir.item("codevisor/busy"))
          ? " · Codevisor in progress or interrupted"
          : present(lane.dir.item("codevisor/context")) ? " · Codevisor warm" : ""
        print("\(lane.name) · \(lane.status) · \(n) saved SwiftPM \(label)\(cv)")
      }
      return 0
    }
    forwardBuildSignals()
    if request.action == "plan" {
      let prefix = present(repo.root.item("Package.swift")) ? "" : "packages/swift"
      guard present(repo.root.item(prefix).item("Package.swift")) else {
        throw Failure("Run plan at a SwiftPM package root or the Codevisor repository root.")
      }
      let plan = try MachineScheduler().withBudget(1, label: "SwiftPM dependency graph") {
        let delta = try SourceDelta(repo: repo, ref: request.base)
        return try DependencyGraph.plan(
          repo: repo, prefix: prefix, delta: delta, full: request.full)
      }
      if request.machineReadable {
        print(String(decoding: try json(plan), as: UTF8.self))
      } else {
        print("Changed targets · " + plan.changedTargets.joined(separator: ", "))
        print(plan.summary)
        print("Build dependencies included · \(plan.buildTargets.count) local targets")
      }
      return 0
    }
    if request.action == "codevisor" {
      let submission = try SourceDelta(repo: repo, ref: request.base, watch: true)
      return try locked(root.item(agent + ".lock")) {
        try withCodevisorWorker { lane in
          try CodevisorBuild(
            repo: repo, request: request, lane: lane.dir, current: submission, agent: agent
          )
          .run()
        }
      }
    }
    if let xcode = request.xcode {
      let snapshot = try BuildInputs(
        repo: repo, configuration: request.configuration, manifest: xcode.manifest)
      return try locked(root.item(agent + ".lock")) {
        try native(xcode, inputs: snapshot, lane: select())
      }
    }
    let snapshot = try BuildInputs(repo: repo, configuration: request.configuration)
    let compiler = try Toolchain(request, at: root)
    if request.action == "warm" {
      for worker in lanes {
        let result = try perform(worker, id: "seed", inputs: snapshot, compiler: compiler)
        if result != 0 { return result }
      }
      return 0
    }
    return try locked(root.item(agent + ".lock")) {
      let lane = try select()
      return try perform(lane, id: agent, inputs: snapshot, compiler: compiler)
    }
  }
}
