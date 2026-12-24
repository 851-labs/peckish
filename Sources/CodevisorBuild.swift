import Darwin
import Foundation

/// Run the repo's own Swift tools. Only the build/test checkout is pooled.
/// Keep the original style commands and their fingerprints in the caller.
/// Never write a partial test pass into the caller's check state.
struct CodevisorBuild {
  let repo: Repo
  let request: BuildRequest
  let lane: URL
  let current: SourceDelta
  let agent: String
  private let prefix = "packages/swift"

  private func inputs() throws -> BuildInputs {
    try BuildInputs(
      repo: repo, configuration: "debug", manifest: prefix + "/Package.swift",
      codevisor: true)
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
    guard lines.contains(where: { $0.hasPrefix("skip swift:test ") }) else {
      throw Failure("Unrecognized Codevisor plan. Use the native check command.")
    }
    if request.full { return [] }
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

  func run() throws -> Int32 {
    guard present(repo.root.item("scripts/test-swift.mjs")),
      present(repo.root.item("scripts/check.mjs")),
      present(repo.root.item("packages/swift/main-serial-executor-suites.json"))
    else {
      throw Failure("Run peckish codevisor at the Codevisor repository root.")
    }
    for name in ["GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"]
    where ProcessInfo.processInfo.environment[name] != nil {
      throw Failure("Use a normal checkout without overriding Git's repository paths.")
    }
    let scheduler = try MachineScheduler()
    // The runner starts half a machine of parallel test bundles. Charge at
    // least this much for the native style lane too. Its own tools control
    // parallelism, so this admits at most two of these jobs at the default
    // budget without an exclusivity barrier behind a long-running test.
    let bundleJobs = max(2, ProcessInfo.processInfo.activeProcessorCount / 2)
    let weight = max(request.jobs, bundleJobs)
    let started = timeMS()
    try validateSubmission()
    let flags = try nativeArguments()
    if !request.testOnly {
      let style = try scheduler.withBudget(weight, label: "Codevisor formatting and lint") {
        try runBuild(
          ["node", "scripts/check.mjs", "--base=" + request.base, "--lanes=swift-style"],
          in: repo.root, via: "/usr/bin/env")
      }
      guard style == 0 else { return style }
    }
    try validateSubmission()
    guard let flags else {
      note("[peckish] Codevisor's planner skipped swift:test.")
      return 0
    }
    return try scheduler.withBudget(weight, label: "Codevisor Swift") {
      let start = timeMS()
      let source = try inputs()
      try validateSubmission()
      // Keep hardware coverage whenever the native planner opts into it,
      // including edits to supporting tools outside the package graph.
      if flags.isEmpty && !request.full {
        note("[peckish] Codevisor requested hardware checks. Keeping the full package.")
      }
      let plan = try DependencyGraph.plan(
        repo: repo, prefix: prefix, delta: current, full: request.full || flags.isEmpty)
      guard !plan.tests.isEmpty else { throw Failure("No Codevisor test targets found.") }
      let compiler = try Toolchain(request, at: lane.deletingLastPathComponent())
      let identity = source.context + "-" + compiler.key
      let dir = lane.item("codevisor")
      let root = dir.item("workspace")
      let receipt = dir.item("context")
      let busy = dir.item("busy")
      let fm = FileManager.default
      try directory(lane)
      try directory(dir)
      guard !present(busy) else {
        throw Failure(
          "This Codevisor worker was interrupted. Check that its tools have exited before removing \(busy.path)."
        )
      }
      let reuse = (try? String(contentsOf: receipt, encoding: .utf8)) == identity && present(root)
      if !reuse && present(root) {
        // A failed or interrupted attempt is never a source of shared state.
        try fm.removeItem(at: root)
      }
      if present(receipt) { try fm.removeItem(at: receipt) }
      let changed = try source.installChecked(in: root, selection: plan, package: prefix)
      try prepareTools(root)
      try requireActiveBuild()
      let ready = timeMS()
      let mode = reuse ? "incremental" : "cold"
      note(
        "[peckish] \(lane.lastPathComponent) · \(mode) · \(changed) files updated · setup \(ready-start) ms · queue and style \(start) ms"
      )
      var args = ["node", "scripts/test-swift.mjs"] + flags + ["-j", String(request.jobs)]
      if request.verbose { args.append("-v") }
      try Data(String(getpid()).utf8).write(to: busy, options: .atomic)
      let code = try runBuild(args, in: root, via: "/usr/bin/env", requireTestRun: true)
      if code < 128 { try fm.removeItem(at: busy) }
      guard code == 0 else { return code }
      guard let final = try? inputs(), final.revision == source.revision else {
        throw ChangedDuringBuild()
      }
      try validateSubmission()
      // A routing hint only. Reuse still requires a matching compiler and
      // input context, and the complete file inventory is always reconciled.
      try Data(agent.utf8).write(to: dir.item("last-worktree"), options: .atomic)
      try Data(identity.utf8).write(to: receipt, options: .atomic)
      note(
        "[peckish] Codevisor done · runner and validation \(timeMS()-ready) ms · worker \(timeMS()-started) ms · total \(timeMS()) ms"
      )
      return 0
    }
  }
}
