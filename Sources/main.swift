import Darwin
import Foundation

private let usage = """
  Peckish · Swift builds and tests shared across Git worktrees
    peckish test [--filter EXPR] [-v]                 Build, link and run tests
    peckish test --affected [--base REF]            Test targets affected by a Git diff
    peckish plan [--base REF] [--json]              Show the SwiftPM test and build scope
    peckish codevisor [--base REF] [--full]         Run Codevisor's Swift checks
                    [--force]                       Run tests even on a native skip
                    [--tests-only]                  Omit formatting and lint
    peckish build [--product NAME | --target NAME]   Build and export products
    peckish build --build-tests                      Build the test bundles
    peckish products                                Show your exported product directory
    peckish warm                                    Prebuild test bundles without running them
    peckish pool                                    Show cache and workers
    peckish machine                                 Show machine reservations

  Use --location auto|local|shared with build, test or codevisor. Auto keeps
  warm local builds and uses shared workers for fresh or projected packages.
  Peckish never caches a test result. Codevisor's native planner can skip a lane.

  Native macOS Xcode examples
    peckish test --project App.xcodeproj --scheme App [--only-testing AppTests]
    peckish build --workspace App.xcworkspace --scheme App

  Use -c debug or -c release. Use the same project and scheme for products.
  By default two workers share the machine budget. SwiftPM and Xcode request four
  jobs. Codevisor divides the budget across workers. The base defaults to HEAD.
  Use --full for all Codevisor test bundles, including unaffected targets.
  Configure PECKISH_BUDGET, PECKISH_WORKERS, PECKISH_JOBS, PECKISH_KEEP and PECKISH_HOME.
  PECKISH_COMPILER_CACHE=off disables compiler cache flags. PECKISH_ARTIFACTS=off
  disables exact product restores. PECKISH_REHASH=1 rereads all file contents.

  Optional diagnostics only
    peckish serve --target NAME [--jobs 4]
    peckish check [--json]
    peckish status [--json]
    peckish stop
  """

private func serve(_ repo: Repo, _ endpoint: Endpoint, target: String, jobs: Int) throws {
  let fd = try endpoint.lock()
  defer { close(fd) }
  unlink(endpoint.info.path)
  let base = try repo.head()
  try repo.ensureBase(base)
  let spec = try repo.describe(target)
  note("Preparing \(target) once with SwiftPM…")
  let scheduler = try MachineScheduler()
  let n = min(jobs, scheduler.capacity)
  _ = try scheduler.withBudget(n, label: "SwiftPM diagnostics setup") {
    try command(
      "/usr/bin/xcrun", ["swift", "build", "-j", String(n), "--target", target], at: repo.root,
      forward: true)
  }
  try repo.ensureBase(base)
  guard Set(spec.files).count == spec.files.count else {
    throw Failure("Duplicate source paths in target.")
  }
  let originals = try Dictionary(uniqueKeysWithValues: spec.files.map { ($0, try repo.read($0)) })
  var impact = Impact(originals)
  let service = try SwiftSession(
    root: repo.root, module: spec.module, base: originals, first: spec.files[0])
  defer { service.close() }
  try repo.ensureBase(base)
  let session = Session(
    epoch: UUID().uuidString, version: protocolID, target: target, base: base, paths: spec.files)
  trapSignals()
  try endpoint.serve(session) { request in
    let start = timeMS()
    try repo.ensureBase(base)
    let plan = impact.plan(request.edits)
    let findings = try service.check(request.edits, plan: plan)
    try repo.ensureBase(base)
    let uncertain = service.unconfirmedBranches(plan)
    var answer = Answer("no_issues_in_scope", "Diagnostics only. Build and tests still required.")
    if findings.contains(where: { $0.severity == "error" }) {
      answer = Answer("issues", "SourceKit found errors. Confirm with the normal build.")
    } else if !uncertain.isEmpty {
      answer = Answer(
        "needs_build",
        "An edited #if branch is inactive or unconfirmed. Build the matching destination for "
          + uncertain.joined(separator: ", ") + ".")
    } else if !plan.reasons.isEmpty || !plan.names.isEmpty {
      var why = plan.reasons
      if !plan.names.isEmpty { why.append("Function signature changed") }
      answer = Answer("needs_build", why.joined(separator: ". ") + ". Run the normal build.")
    }
    answer.base = base
    answer.target = target
    answer.changed = request.edits.keys.sorted()
    answer.probed = plan.files
    answer.affectedNames = plan.names
    answer.diagnostics = findings
    answer.serverMs = timeMS() - start
    return answer
  }
}

private func client(_ action: String, _ repo: Repo, _ endpoint: Endpoint) throws -> Answer {
  let session = try endpoint.session()
  let allow = Set(session.paths)
  if action != "check" {
    return try endpoint.sendRequest(Request(epoch: session.epoch, action: action, edits: [:]))
  }
  let edits: [String: String]
  do { edits = try repo.edits(vs: session.base, allow: allow) } catch {
    return Answer("needs_build", String(describing: error))
  }
  guard !edits.isEmpty else {
    return Answer(
      "needs_build",
      "No modified Swift files against \(session.base.prefix(10)). No diagnostic check was performed."
    )
  }
  let req = Request(epoch: session.epoch, action: "check", edits: edits)
  let snapshot = digest(try json(req))
  var answer = try endpoint.sendRequest(req)
  // Git compares the full working tree, including staged and committed changes,
  // to the prepared reference. Compare exact encoded bytes, not normalized text.
  if answer.status != "unavailable" {
    guard let fresh = try? repo.edits(vs: session.base, allow: allow),
      let encoded = try? json(Request(epoch: session.epoch, action: "check", edits: fresh)),
      digest(encoded) == snapshot
    else {
      return Answer("superseded", "The edits changed during the check. Check the new snapshot.")
    }
  }
  answer.snapshot = snapshot
  return answer
}

private func run() throws -> Answer? {
  let args = Array(CommandLine.arguments.dropFirst())
  if args.isEmpty || args == ["--help"] || args == ["help"] {
    print(usage)
    return nil
  }
  guard let action = args.first else { return nil }
  if args == ["machine"] {
    try MachineScheduler().report()
    return nil
  }
  if action == "serve" {
    guard args.count == 3 || args.count == 5, args[1] == "--target", !args[2].hasPrefix("-"),
      args.count == 3 || args[3] == "--jobs", let jobs = Int(args.count == 5 ? args[4] : "4"),
      jobs > 0 && jobs <= 128
    else { throw Failure(usage) }
    let repo = try Repo()
    try serve(repo, Endpoint(key: repo.key), target: args[2], jobs: jobs)
    return nil
  }
  guard ["check", "status", "stop"].contains(action), args.count == 1 || args == [action, "--json"]
  else {
    throw Failure(usage)
  }
  let repo = try Repo()
  return try client(action, repo, Endpoint(key: repo.key))
}

private func finish(_ result: Answer) -> Never {
  var answer = result
  answer.elapsedMs = timeMS()
  if CommandLine.arguments.contains("--json"), let data = try? json(answer) {
    print(String(decoding: data, as: UTF8.self))
  } else {
    print(answer.summary())
  }
  exit(answer.code)
}

_ = clockStart
signal(SIGPIPE, SIG_IGN)
let buildArguments = Array(CommandLine.arguments.dropFirst())
if let action = buildArguments.first,
  ["build", "test", "warm", "products", "pool", "plan", "codevisor"].contains(action)
{
  do {
    let code = try BuildPool(BuildRequest(buildArguments)).run()
    exit(code)
  } catch let change as ChangedDuringBuild {
    note("[peckish] \(change)")
    exit(3)
  } catch {
    note("[peckish] \(error)")
    exit(2)
  }
}

do { if let answer = try run() { finish(answer) } } catch {
  finish(Answer("unavailable", String(describing: error)))
}
