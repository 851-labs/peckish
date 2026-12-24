import Darwin
import Foundation

/// Run the repo's own Swift tools. Only the build/test checkout is pooled.
/// Keep the original style commands and their fingerprints in the caller.
/// Never write a partial test pass into the caller's check state.
struct CodevisorBuild {
  let repo: Repo
  let request: BuildRequest
  let pool: URL
  let current: SourceDelta
  let agent: String
  private let prefix = "packages/swift"

  struct Prepared {
    let flags: [String]
    let graph: GraphCache
    let plan: TestPlan
    let source: BuildInputs?
    let context: String
    let key: String
    var local: Bool { source == nil }
  }

  private func nativeArguments() throws -> [String]? {
    let output = try command(
      "/usr/bin/env",
      [
        "node", "scripts/check.mjs", "--base=" + request.base, "--lanes=swift", "--dry-run",
      ], at: repo.root)
    let lines = String(decoding: output, as: UTF8.self).split(separator: "\n").map {
      $0.trimmingCharacters(in: .whitespaces)
    }
    let prefix = "run  node scripts/test-swift.mjs"
    if let step = lines.first(where: { $0.hasPrefix(prefix) }) {
      let rest = step.dropFirst(prefix.count)
      if rest.hasPrefix("  (") { return [] }
      if rest.hasPrefix(" --skip-hardware-codec-tests  (") {
        return ["--skip-hardware-codec-tests"]
      }
      throw Failure("Unrecognized Codevisor Swift options. Use the native check command.")
    }
    guard
      lines.contains(where: {
        $0.hasPrefix("skip swift:test ")
          && ($0.hasSuffix("(unchanged)") || $0.hasSuffix("(passed on these inputs before)"))
      })
    else {
      throw Failure("Unrecognized Codevisor plan. Use the native check command.")
    }
    if request.force { return [] }
    return nil
  }

  private func prepareTools(_ root: URL) throws {
    // This private Git boundary keeps Turbo's workspace input discovery local.
    // It is not a linked checkout of the user's source repository.
    if !present(root.item(".git")) {
      try command("/usr/bin/git", ["init", "--quiet"], at: root)
    }
    let bin = root.item("node_modules/.bin")
    try directory(bin)
    let link = bin.item("turbo")
    let source = repo.root.item("node_modules/.bin/turbo")
    let fm = FileManager.default
    if present(link) {
      guard (try? fm.destinationOfSymbolicLink(atPath: link.path)) != nil else {
        throw Failure("Unexpected managed Turbo installation.")
      }
      try fm.removeItem(at: link)
    }
    if fm.isExecutableFile(atPath: source.path) {
      try fm.createSymbolicLink(atPath: link.path, withDestinationPath: source.path)
    }
  }

  private func validateSubmission() throws {
    guard try SourceDelta(repo: repo, ref: request.base, watch: true) == current else {
      throw ChangedDuringBuild()
    }
  }

  private var weight: Int {
    max(request.jobs, max(2, ProcessInfo.processInfo.activeProcessorCount / 2))
  }

  func validateRepository() throws {
    guard present(repo.root.item("scripts/test-swift.mjs")),
      present(repo.root.item("scripts/check.mjs")),
      present(repo.root.item("packages/swift/main-serial-executor-suites.json"))
    else { throw Failure("Run peckish codevisor at the Codevisor repository root.") }
    for name in ["GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"]
    where ProcessInfo.processInfo.environment[name] != nil {
      throw Failure("Use a normal checkout without overriding Git's repository paths.")
    }
  }

  // A full request with existing local products needs neither a package
  // projection nor a worker. Let Codevisor own its normal planner, parallel
  // lanes and receipts directly whenever no compiler cap is needed.
  func nativeIfIdle() throws -> Int32? {
    guard request.full, request.location == .auto, !request.verbose, !request.force,
      !request.testOnly, getenv("PECKISH_JOBS") == nil,
      try request.useLocal(in: repo.root.item(prefix), partial: false)
    else { return nil }
    let cpus = ProcessInfo.processInfo.activeProcessorCount
    return try MachineScheduler().whenIdle(cpus, label: "Codevisor native") {
      try validateSubmission()
      let log = repo.root.item("tmp/build/check/swift_test.log")
      func stamp() -> FileStamp? {
        var st = stat()
        guard lstat(log.path, &st) == 0, st.st_mode & S_IFMT == S_IFREG else { return nil }
        return FileStamp(st)
      }
      let previous = stamp()
      note("[peckish] Location · local · native full check")
      note("[peckish] Compiler · native local parallelism · machine idle at admission")
      let code = try runBuild(
        ["node", "scripts/check.mjs", "--base=" + request.base, "--lanes=swift-style,swift"],
        in: repo.root, via: "/usr/bin/env")
      guard code == 0 else { return code }
      try validateSubmission()
      if let current = stamp(), current != previous {
        let stream = try Data(contentsOf: log, options: .mappedIfSafe)
        guard hasPassedTests(stream), stamp() == current else {
          note("[peckish] Missing or unstable native Swift test result.")
          return 4
        }
      } else {
        // A stale test log is never evidence of a new run.
        guard try nativeArguments() == nil else {
          note("[peckish] No new Swift run and no recognized native skip.")
          return 4
        }
        note("[peckish] Codevisor's planner skipped swift:test. No build worker requested.")
      }
      return 0
    }
  }

  // Honor the caller's planner before asking for a worker. A native success
  // can only come from Codevisor itself. Never write a narrowed run to it.
  func prepare() throws -> Prepared? {
    let scheduler = try MachineScheduler()
    return try scheduler.withBudget(max(1, scheduler.capacity / 4), label: "Codevisor plan") {
      let started = timeMS()
      try validateSubmission()
      guard let flags = try nativeArguments() else { return nil }
      let compiler = try Toolchain(request, at: pool)
      let graph = GraphCache(root: pool, compiler: compiler.key)
      if flags.isEmpty && !request.full {
        note("[peckish] Hardware checks enabled. Keeping the full package.")
      }
      let plan = try DependencyGraph.plan(
        repo: repo, prefix: prefix, delta: current, full: request.full || flags.isEmpty,
        cache: graph)
      guard !plan.tests.isEmpty else { throw Failure("No Codevisor test targets found.") }
      let local = try request.useLocal(in: repo.root.item(prefix), partial: plan.partial)
      let source =
        try local
        ? nil
        : BuildInputs(
          repo: repo, configuration: "debug", manifest: prefix + "/Package.swift", codevisor: true,
          indexFile: pool.item("inputs").item(agent + ".index"))
      let context = digest(
        try json(["cv3-digest", source?.context ?? "", compiler.key, String(request.jobs)]))
      let key = digest(
        try json([
          context, source?.revision ?? "", digest(try json(plan.buildTargets)),
          digest(try json(flags)),
        ]))
      note(
        "[peckish] Plan · \(timeMS()-started) ms · \(source?.count ?? 0) entries · \(source?.readCount ?? 0) content reads · \(key.prefix(12))"
      )
      return Prepared(
        flags: flags, graph: graph, plan: plan, source: source, context: context, key: key)
    }
  }

  private func style() throws -> Int32 {
    try runBuild(
      ["node", "scripts/check.mjs", "--base=" + request.base, "--lanes=swift-style"],
      in: repo.root, via: "/usr/bin/env", style: true)
  }

  func skipped() throws -> Int32 {
    try validateSubmission()
    note("[peckish] Codevisor's planner skipped swift:test. No build worker requested.")
    if !request.testOnly {
      let result = try MachineScheduler().withBudget(weight, label: "Codevisor style") {
        try style()
      }
      if result != 0 { return result }
    }
    try validateSubmission()
    return 0
  }

  func run(_ job: Prepared, lane: URL? = nil) throws -> Int32 {
    let scheduler = try MachineScheduler()
    let cpus = ProcessInfo.processInfo.activeProcessorCount
    let automatic = job.local && getenv("PECKISH_JOBS") == nil
    let upTo = automatic ? min(scheduler.capacity, cpus) : weight
    return try scheduler.withBudget(weight, idle: upTo, label: "Codevisor Swift") { granted in
      let started = timeMS()
      let store = lane.map {
        CodevisorStore(
          lane: $0, context: job.context, key: job.key, agent: agent, keep: request.keep)
      }
      let root = store?.root ?? repo.root
      let graph = TaskGraph()
      // Each branch writes one flag. Read them only after the queue joins.
      var stylePassed = request.testOnly
      var failedTests = false
      var end = ["swift"]
      if !request.testOnly {
        try graph.add("style") {
          let result = try self.style()
          stylePassed = result == 0
          return result
        }
        end.append("style")
      }
      try graph.add("prepare") {
        try self.validateSubmission()
        if let source = job.source, let store {
          let (mode, reason) = try store.begin()
          let changed = try source.installChecked(
            in: root, selection: job.plan, package: self.prefix, cache: job.graph)
          try self.prepareTools(root)
          note("[peckish] Location · shared · \(reason) · \(job.key.prefix(12))")
          note(
            "[peckish] \(store.lane.lastPathComponent) · \(mode) · \(changed) files updated · setup \(timeMS()-started) ms · admitted \(started) ms"
          )
        } else if job.local && store == nil {
          note(
            "[peckish] Location · local · \(self.request.location == .local ? "requested" : "existing Swift products")"
          )
          note("[peckish] \(job.plan.summary)")
        } else {
          throw Failure("Invalid build location.")
        }
        return 0
      }
      try graph.add("swift", after: ["prepare"]) {
        var args = ["node", "scripts/test-swift.mjs"] + job.flags
        if automatic && granted >= cpus {
          note("[peckish] Compiler · native local parallelism · machine idle at admission")
        } else {
          let jobs = automatic && granted > self.weight ? granted : self.request.jobs
          args += ["-j", String(jobs)]
          note("[peckish] Compiler · \(jobs) jobs")
        }
        if self.request.verbose { args.append("-v") }
        if let store { try Data(String(getpid()).utf8).write(to: store.busy, options: .atomic) }
        let code = try runBuild(
          args, in: root, via: "/usr/bin/env", requireTestRun: true,
          testFailure: store == nil ? nil : { failedTests = true })
        if code < 128, let store { try FileManager.default.removeItem(at: store.busy) }
        return code
      }
      try graph.add("verify", after: end) {
        try self.validateSubmission()
        try job.source?.verifyCurrent()
        return 0
      }
      if let store {
        try graph.add("publish", after: ["verify"]) {
          try store.finish()
          return 0
        }
      }
      let code = try graph.run(parallelism: min(2, scheduler.capacity))
      if code == 1, stylePassed, failedTests, let store, let source = job.source {
        do {
          try requireActiveBuild()
          try validateSubmission()
          try source.verifyCurrent()
          try store.retainPrivateRetry()
        } catch {
          note("[peckish] Dropping failed test build · \(error)")
        }
      }
      note(
        "[peckish] Codevisor done · worker \(timeMS()-started) ms · total \(timeMS()) ms · exit \(code)"
      )
      return code
    }
  }
}
