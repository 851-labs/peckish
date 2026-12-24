import Darwin
import Foundation

struct BuildRequest {
  let action: String
  let jobs: Int
  let lanes: Int
  let keep: Int
  var configuration = "debug"
  var swiftArguments = [String]()
  var verbose = false
  var xcode: XcodeSelection?

  init(_ args: [String]) throws {
    guard let first = args.first, ["build", "test", "warm", "pool", "products"].contains(first)
    else {
      throw Failure("Expected build, test, warm, pool or products.")
    }
    action = first
    func value(_ name: String, _ fallback: Int, _ range: ClosedRange<Int>) throws -> Int {
      guard let raw = getenv(name) else { return fallback }
      guard let n = Int(String(cString: raw)), range.contains(n) else {
        throw Failure("\(name) must be in \(range).")
      }
      return n
    }
    jobs = try value("PECKISH_JOBS", 4, 1...128)
    lanes = try value("PECKISH_WORKERS", 2, 1...16)
    keep = try value("PECKISH_KEEP", 16, 1...256)
    var it = args.dropFirst().makeIterator()
    var selected = 0
    var container: String?
    var scheme: String?
    var tests = [String]()
    while let flag = it.next() {
      switch flag {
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
    if container != nil || scheme != nil || !tests.isEmpty {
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
    let id =
      "\(path):\(info.st_size):\(info.st_mtimespec.tv_sec):\(info.st_mtimespec.tv_nsec):\(ProcessInfo.processInfo.operatingSystemVersionString)"
    let version = String(digest(Data(id.utf8)).prefix(20))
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

// The subprocess inherits the caller's environment and stdio. Always let
// the build system validate its incremental state, even on exact snapshot hits.
func runBuild(_ args: [String], in project: URL) throws -> Int32 {
  let process = Process()
  process.executableURL = URL(fileURLWithPath: "/usr/bin/xcrun")
  process.currentDirectoryURL = project
  process.arguments = args
  var env = ProcessInfo.processInfo.environment
  env["PWD"] = project.path
  process.environment = env
  process.standardInput = FileHandle.nullDevice
  process.standardOutput = FileHandle.standardOutput
  let stderrPipe = Pipe()
  process.standardError = stderrPipe
  let done = DispatchSemaphore(value: 0)
  process.terminationHandler = { _ in done.signal() }
  try process.run()
  activeBuildPID = process.processIdentifier
  defer { activeBuildPID = 0 }
  if askedToStop != 0 { _ = Darwin.kill(activeBuildPID, askedToStop) }
  // SwiftPM can report success on an empty filter. Forward output as it arrives
  // and make its explicit warning actionable for agents, even across pipe chunks.
  let empty = Data("warning: No matching test cases were run".utf8)
  var tail = Data()
  var noTests = false
  while true {
    let chunk = stderrPipe.fileHandleForReading.availableData
    if chunk.isEmpty { break }
    try? FileHandle.standardError.write(contentsOf: chunk)
    if !noTests {
      let window = tail + chunk
      noTests = window.range(of: empty) != nil
      tail = Data(window.suffix(empty.count - 1))
    }
  }
  done.wait()
  if askedToStop != 0 { return 128 + askedToStop }
  if process.terminationStatus == 0 && args.starts(with: ["swift", "test"]) && noTests {
    note("[peckish] No matching tests ran. Check the test filter.")
    return 4
  }
  return process.terminationReason == .exit
    ? process.terminationStatus : 128 + process.terminationStatus
}

nonisolated(unsafe) private var activeBuildPID: sig_atomic_t = 0
nonisolated(unsafe) private var askedToStop: sig_atomic_t = 0

func forwardBuildSignals() {
  for value in [SIGTERM, SIGINT, SIGHUP] {
    signal(value) { sig in
      askedToStop = sig
      let pid = activeBuildPID
      if pid > 0 { _ = Darwin.kill(pid, sig) }
    }
  }
}
func requireActiveBuild() throws {
  if askedToStop != 0 { throw Failure("Build cancelled.") }
}
