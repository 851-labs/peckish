import Darwin
import Foundation

enum BuildLocation: String {
  case auto, local, shared
}

struct BuildRequest {
  let action: String
  let jobs: Int
  let lanes: Int
  let keep: Int
  var configuration = "debug"
  var swiftArguments = [String]()
  var verbose = false
  var xcode: XcodeSelection?
  var affected = false
  var base = "HEAD"
  var full = false
  var force = false
  var machineReadable = false
  var testOnly = false
  var location: BuildLocation = .auto

  init(_ args: [String]) throws {
    guard let first = args.first,
      ["build", "test", "warm", "pool", "products", "plan", "codevisor"].contains(first)
    else {
      throw Failure("Expected build, test, warm, pool, products, plan or codevisor.")
    }
    action = first
    if let raw = ProcessInfo.processInfo.environment["PECKISH_LOCATION"] {
      guard let place = BuildLocation(rawValue: raw) else {
        throw Failure("PECKISH_LOCATION must be auto, local or shared.")
      }
      location = place
    }
    func value(_ name: String, _ fallback: Int, _ range: ClosedRange<Int>) throws -> Int {
      guard let raw = getenv(name) else { return fallback }
      guard let n = Int(String(cString: raw)), range.contains(n) else {
        throw Failure("\(name) must be in \(range).")
      }
      return n
    }
    lanes = try value("PECKISH_WORKERS", 2, 1...16)
    let budget = try MachineScheduler.configuredBudget()
    let preferred = first == "codevisor" ? min(128, max(1, budget / lanes)) : 4
    jobs = try min(value("PECKISH_JOBS", preferred, 1...128), budget)
    keep = try value("PECKISH_KEEP", 16, 1...256)
    var it = args.dropFirst().makeIterator()
    var selected = 0
    var hasBase = false
    var container: String?
    var scheme: String?
    var tests = [String]()
    while let flag = it.next() {
      switch flag {
      case "--location":
        guard ["build", "test", "codevisor"].contains(first), let value = it.next(),
          let place = BuildLocation(rawValue: value)
        else {
          throw Failure("Use --location auto, local or shared with build, test or codevisor.")
        }
        location = place
      case "--affected":
        guard first == "test" else { throw Failure("Use peckish test --affected.") }
        affected = true
      case "--base":
        guard !hasBase, let revision = it.next(), !revision.isEmpty, !revision.hasPrefix("-") else {
          throw Failure("Expected a Git revision after --base.")
        }
        hasBase = true
        base = revision
      case "--json":
        guard first == "plan" else { throw Failure("Use peckish plan --json.") }
        machineReadable = true
      case "--full":
        guard first == "codevisor" || first == "plan" else {
          throw Failure("Use --full with codevisor or plan.")
        }
        full = true
      case "--force":
        guard first == "codevisor" else { throw Failure("Use --force with codevisor.") }
        force = true
      case "--tests-only":
        guard first == "codevisor" else { throw Failure("Use --tests-only with codevisor.") }
        testOnly = true
      case "--project", "--workspace":
        guard container == nil, let name = it.next(),
          name.hasSuffix(flag == "--project" ? ".xcodeproj" : ".xcworkspace"),
          !name.hasPrefix("/"), !name.hasPrefix("-"),
          name.split(separator: "/", omittingEmptySubsequences: false).allSatisfy({
            $0 != ".." && $0 != "." && !$0.isEmpty
          })
        else {
          throw Failure(
            "Use one relative path to an Xcode project or workspace, for example --project App.xcodeproj."
          )
        }
        container = name
      case "--scheme":
        guard scheme == nil, let name = it.next(), !name.isEmpty, !name.hasPrefix("-") else {
          throw Failure("Expected one shared Xcode scheme name.")
        }
        scheme = name
      case "--only-testing":
        guard first == "test", let name = it.next(), !name.isEmpty, !name.hasPrefix("-") else {
          throw Failure("Use --only-testing Target[/Suite[/Test]] with an Xcode test.")
        }
        tests.append(name)
      case "-c", "--configuration":
        guard let c = it.next(), ["debug", "release"].contains(c) else {
          throw Failure("Use -c debug or -c release.")
        }
        configuration = c
      case "-v", "--verbose": verbose = true
      case "--filter", "--skip":
        guard first == "test", let argument = it.next(), !argument.isEmpty, !argument.hasPrefix("-")
        else {
          throw Failure("Expected a test expression after \(flag).")
        }
        swiftArguments += [flag, argument]
      case "--enable-xctest", "--disable-xctest", "--enable-swift-testing",
        "--disable-swift-testing", "--no-parallel":
        guard first == "test" else { throw Failure("This option is for tests only.") }
        swiftArguments.append(flag)
      case "--product", "--target":
        guard first == "build", let target = it.next(), !target.isEmpty, !target.hasPrefix("-")
        else {
          throw Failure("Expected a product or target name for build.")
        }
        selected += 1
        swiftArguments += [flag, target]
      case "--build-tests":
        guard first == "build" else { throw Failure("Use peckish build --build-tests.") }
        selected += 1
        swiftArguments.append(flag)
      default:
        throw Failure(
          "Unsupported pooled option \(flag). Use the original build command for custom flags.")
      }
    }
    if hasBase && !affected && first != "codevisor" && first != "plan" {
      throw Failure("Use --base with plan, codevisor, or test --affected.")
    }
    if ["plan", "codevisor"].contains(first), configuration != "debug" {
      throw Failure("This command uses the debug configuration.")
    }
    if affected && (swiftArguments.contains("--filter") || swiftArguments.contains("--skip")) {
      throw Failure("Choose automatic target selection or an explicit test filter.")
    }
    if container != nil || scheme != nil || !tests.isEmpty {
      guard location != .local else {
        throw Failure("Xcode uses worktree-specific DerivedData. Use --location auto.")
      }
      guard !affected, !["plan", "codevisor"].contains(first) else {
        throw Failure("Automatic target selection requires SwiftPM.")
      }
      guard let container, let scheme else {
        throw Failure("Specify --project or --workspace together with --scheme for macOS builds.")
      }
      guard swiftArguments.isEmpty || swiftArguments == ["--build-tests"] else {
        throw Failure(
          "Use --only-testing with Xcode. SwiftPM options are unsupported for this request.")
      }
      xcode = XcodeSelection(container: container, scheme: scheme, tests: tests)
    }
    guard selected <= 1 else {
      throw Failure("Choose one of --build-tests, --target or --product.")
    }
  }

  var subcommand: String { action == "test" ? "test" : "build" }
  func useLocal(in package: URL, partial: Bool) throws -> Bool {
    guard !partial else {
      if location == .local {
        throw Failure(
          "A projected package needs a private worker. Use --full for local Codevisor tests.")
      }
      return false
    }
    guard location == .auto else { return location == .local }
    let folder = package.item(".build")
    var metadata = stat()
    guard lstat(folder.path, &metadata) == 0, metadata.st_mode & S_IFMT == S_IFDIR else {
      return false
    }
    let candidates = [
      folder.item("out/Products/" + configuration.capitalized), folder.item(configuration),
    ]
    return candidates.contains { candidate in
      let bin = candidate.resolvingSymlinksInPath()
      if action == "codevisor" {
        guard bin.path.hasPrefix(folder.resolvingSymlinksInPath().path + "/"),
          let names = try? FileManager.default.contentsOfDirectory(atPath: bin.path)
        else { return false }
        return names.contains { name in
          guard name.hasSuffix(".xctest") else { return false }
          let binary = bin.item(name).item("Contents/MacOS").item(String(name.dropLast(7)))
          var product = stat()
          return lstat(binary.path, &product) == 0 && product.st_mode & S_IFMT == S_IFREG
            && product.st_mode & 0o111 != 0 && product.st_size > 0
        }
      }
      return bin.path.hasPrefix(folder.resolvingSymlinksInPath().path + "/")
        && (try? FileManager.default.contentsOfDirectory(atPath: bin.path).contains {
          $0.hasSuffix(".xctest") || $0.hasSuffix(".swiftmodule") || $0 == "Modules"
            || $0.hasSuffix(".build")
            || FileManager.default.isExecutableFile(atPath: bin.item($0).path)
        }) == true
    }
  }
  func arguments(_ caching: [String]) -> [String] {
    var options = [
      "swift", subcommand, "-c", configuration, "-j", String(jobs), "--disable-index-store",
    ]
    if action == "warm" { options.append("--build-tests") }
    if verbose { options.append("-v") }
    options += caching
    return options + swiftArguments
  }
}

struct Toolchain {
  let key: String
  let caching: [String]

  init(_ request: BuildRequest, at root: URL) throws {
    let data = try command("/usr/bin/xcrun", ["--find", "swift"], at: root)
    let path = String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
    var info = stat()
    guard stat(path, &info) == 0 else { throw Failure("Swift toolchain not found.") }
    var id = [
      path, String(describing: FileStamp(info)),
      ProcessInfo.processInfo.operatingSystemVersionString,
    ]
    let bin = URL(fileURLWithPath: path).deletingLastPathComponent()
    for tool in ["swift-frontend", "swift-package", "swift-build", "clang", "ld"] {
      if stat(bin.item(tool).path, &info) == 0 {
        id.append(tool + String(describing: FileStamp(info)))
      }
    }
    let sdk = try command("/usr/bin/xcrun", ["--sdk", "macosx", "--show-sdk-path"], at: root)
    let sdkPath = String(decoding: sdk, as: UTF8.self).trimmingCharacters(in: .newlines)
    id.append(sdkPath)
    for file in [sdkPath, sdkPath + "/SDKSettings.json"] {
      if stat(file, &info) == 0 { id.append(String(describing: FileStamp(info))) }
    }
    let env = ProcessInfo.processInfo.environment
    for name in [
      "SDKROOT", "DEVELOPER_DIR", "TOOLCHAINS", "MACOSX_DEPLOYMENT_TARGET", "SWIFT_EXEC",
      "SWIFT_DRIVER_SWIFT_FRONTEND_EXEC",
    ] {
      id.append(name + "=" + (env[name] ?? ""))
    }
    let version = String(digest(try json(id)).prefix(32))
    if request.action == "codevisor" || request.action == "plan" {
      key = version
      caching = []
      return
    }
    let flagfile = root.item("swift-\(version)-\(request.subcommand).capability")
    let supported: Bool
    if let flags = try? String(contentsOf: flagfile, encoding: .utf8) {
      supported = flags == "yes"
    } else {
      let out = try command(
        "/usr/bin/xcrun", ["swift", request.subcommand, "--help-hidden"], at: root)
      let text = String(decoding: out, as: UTF8.self)
      supported = [
        "--enable-build-caching", "--enable-build-cache-prefix-mapping", "--build-cache-path",
      ].allSatisfy { text.contains($0) }
      try Data((supported ? "yes" : "no").utf8).write(to: flagfile, options: .atomic)
    }
    let enable = supported && ProcessInfo.processInfo.environment["PECKISH_COMPILER_CACHE"] != "off"
    caching =
      enable
      ? [
        "--enable-build-caching", "--enable-build-cache-prefix-mapping", "--build-cache-path",
        root.item("compiler-cache").path,
      ] : []
    key = version + (enable ? "-cached" : "-incremental")
  }
}

func hasPassedTests(_ data: Data) -> Bool {
  guard data.range(of: Data("Test run with ".utf8)) != nil else { return false }
  return String(decoding: data, as: UTF8.self).range(
    of: #"Test run with [1-9][0-9]* tests? (in [0-9]+ suites? )?passed "#,
    options: .regularExpression) != nil
}

// The subprocess inherits the caller's environment and stdio. Always let
// the build system validate its incremental state, even on exact snapshot hits.
func runBuild(
  _ args: [String], in project: URL, via program: String = "/usr/bin/xcrun",
  requireTestRun: Bool = false, style: Bool = false, testFailure: (() -> Void)? = nil
) throws -> Int32 {
  let process = Process()
  process.executableURL = URL(fileURLWithPath: program)
  process.currentDirectoryURL = project
  process.arguments = args
  var env = ProcessInfo.processInfo.environment
  env["PWD"] = project.path
  process.environment = env
  process.standardInput = FileHandle.nullDevice
  process.standardOutput = FileHandle.standardOutput
  let stderrPipe = Pipe()
  process.standardError = stderrPipe
  if requireTestRun { process.standardOutput = stderrPipe }
  let done = DispatchSemaphore(value: 0)
  process.terminationHandler = { _ in done.signal() }
  try process.run()
  let child = process.processIdentifier
  let pid = getpgid(child) == child ? -child : child
  if style { activeStylePID = pid } else { activeBuildPID = pid }
  defer { if style { activeStylePID = 0 } else { activeBuildPID = 0 } }
  if askedToStop != 0 { _ = Darwin.kill(pid, askedToStop) }
  // SwiftPM can report success on an empty filter. Forward output as it arrives
  // and make its explicit warning actionable for agents, even across pipe chunks.
  let empty = Data("warning: No matching test cases were run".utf8)
  var tail = Data()
  var noTests = false
  var sawTestRun = false
  var compiled = false
  var assertion = false
  let completion = Data("Build complete!".utf8)
  let failure = Data(" failed after ".utf8)
  while true {
    let chunk = stderrPipe.fileHandleForReading.availableData
    if chunk.isEmpty { break }
    let destination = requireTestRun ? FileHandle.standardOutput : FileHandle.standardError
    try? destination.write(contentsOf: chunk)
    if requireTestRun && (!sawTestRun || (testFailure != nil && !assertion)) {
      let window = tail + chunk
      if !sawTestRun { sawTestRun = hasPassedTests(window) }
      if testFailure != nil {
        if !compiled { compiled = window.range(of: completion) != nil }
        if compiled, !assertion, window.range(of: failure) != nil {
          assertion =
            String(decoding: window, as: UTF8.self).range(
              of: #"Test run with [1-9][0-9]* tests? (in [0-9]+ suites? )?failed after "#,
              options: .regularExpression) != nil
        }
      }
      tail = Data(window.suffix(192))
    } else if !requireTestRun && !noTests {
      let window = tail + chunk
      noTests = window.range(of: empty) != nil
      tail = Data(window.suffix(empty.count - 1))
    }
  }
  done.wait()
  if askedToStop != 0 { return 128 + askedToStop }
  if assertion, process.terminationReason == .exit, process.terminationStatus == 1 {
    testFailure?()
  }
  if process.terminationStatus == 0 && requireTestRun && !sawTestRun {
    note("[peckish] Codevisor reported no completed Swift tests.")
    return 4
  }
  if process.terminationStatus == 0 && args.starts(with: ["swift", "test"]) && noTests {
    note("[peckish] No matching tests ran. Check the test filter.")
    return 4
  }
  return process.terminationReason == .exit
    ? process.terminationStatus : 128 + process.terminationStatus
}

nonisolated(unsafe) private var activeBuildPID: sig_atomic_t = 0
nonisolated(unsafe) private var activeStylePID: sig_atomic_t = 0
nonisolated(unsafe) private var askedToStop: sig_atomic_t = 0

func forwardBuildSignals() {
  for value in [SIGTERM, SIGINT, SIGHUP] {
    signal(value) { sig in
      askedToStop = sig
      let pid = activeBuildPID
      if pid != 0 && pid != -1 { _ = Darwin.kill(pid, sig) }
      let style = activeStylePID
      if style != 0 && style != -1 { _ = Darwin.kill(style, sig) }
    }
  }
}
func requireActiveBuild() throws {
  if askedToStop != 0 { throw Failure("Build cancelled.") }
}
