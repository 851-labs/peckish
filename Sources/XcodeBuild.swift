import Darwin
import Foundation

// Use Xcode's own compilation cache across roots. Each worktree has a
// different build database, DerivedData tree and result bundle.
struct XcodeSelection {
  let container: String
  let scheme: String
  let tests: [String]

  var isWorkspace: Bool { container.hasSuffix(".xcworkspace") }
  var manifest: String {
    container + (isWorkspace ? "/contents.xcworkspacedata" : "/project.pbxproj")
  }
  var scope: String { "\u{0}\(container)\u{0}\(scheme)" }

  func run(
    _ request: BuildRequest, at checkout: URL, root: URL, state: URL
  ) throws -> Int32 {
    let derived = state.item("DerivedData")
    let bundle = state.item("Latest.xcresult")
    let testing = request.action == "test"
    let buildTests = request.action == "warm" || request.swiftArguments == ["--build-tests"]
    let operation = testing ? "test" : (buildTests ? "build-for-testing" : "build")
    try directory(state)
    let cache = root.item("xcode-cas")
    let caching = ProcessInfo.processInfo.environment["PECKISH_COMPILER_CACHE"] != "off"
    var args = [
      "xcodebuild", isWorkspace ? "-workspace" : "-project", container, "-scheme", scheme,
      "-configuration", request.configuration.capitalized, "-destination",
      "platform=macOS,arch=\(hostArchitecture)",
      "-jobs", String(request.jobs), "-derivedDataPath", derived.path,
    ]
    if testing {
      if present(bundle) { try FileManager.default.removeItem(at: bundle) }
      args += ["-resultBundlePath", bundle.path, "-parallel-testing-enabled", "NO"]
      args += tests.map { "-only-testing:" + $0 }
    }
    args += ["COMPILER_INDEX_STORE_ENABLE=NO"]
    if caching {
      try directory(cache)
      args += [
        "COMPILATION_CACHE_ENABLE_CACHING=YES", "COMPILATION_CACHE_CAS_PATH=\(cache.path)",
        "SWIFT_ENABLE_PREFIX_MAPPING=YES", "SWIFT_ENABLE_PROJECT_PREFIX_MAPPING=YES",
        "CLANG_ENABLE_PREFIX_MAPPING=YES", "CLANG_ENABLE_PROJECT_PREFIX_MAPPING=YES",
      ]
      if request.verbose { args.append("COMPILATION_CACHE_ENABLE_DIAGNOSTIC_REMARKS=YES") }
    } else {
      args.append("COMPILATION_CACHE_ENABLE_CACHING=NO")
    }
    args.append(operation)
    note(
      "[peckish] xcodebuild \(operation) · \(scheme) · \(caching ? "shared compiler cache requested" : "compiler cache off")"
    )
    let result = try runBuild(args, in: checkout)
    guard testing else { return result }
    if present(bundle) { note("[peckish] Test results \(bundle.path)") }
    guard result == 0 else { return result }
    let summary = try command(
      "/usr/bin/xcrun",
      ["xcresulttool", "get", "test-results", "summary", "--path", bundle.path, "--compact"],
      at: checkout)
    let counts = try JSONDecoder().decode(TestCounts.self, from: summary)
    guard counts.passedTests + (counts.expectedFailures ?? 0) > 0 else {
      note("[peckish] No tests ran. Check the scheme and --only-testing selection.")
      return 4
    }
    guard counts.failedTests == 0 else { return 1 }
    note("[peckish] \(counts.passedTests) passed · \(counts.skippedTests ?? 0) skipped")
    return 0
  }

  private struct TestCounts: Decodable {
    let passedTests: Int
    let failedTests: Int
    let expectedFailures: Int?
    let skippedTests: Int?
  }

  private var hostArchitecture: String {
    #if arch(arm64)
      return "arm64"
    #else
      return "x86_64"
    #endif
  }
}
