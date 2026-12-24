import Darwin
import Foundation
import SwiftParser
import SwiftSyntax

/// Swift manifests can run arbitrary code. Only persist graphs for a small
/// declarative subset. Unknown forms go through SwiftPM every time.
struct ManifestShape {
  let text: String
  let hasExternalInputs: Bool

  init?(_ data: Data) {
    guard let manifest = String(data: data, encoding: .utf8) else { return nil }
    let syntax = Parser.parse(source: manifest)
    guard !syntax.hasError else { return nil }
    var bindings = Set<String>()
    var imported = false
    var external = false
    let allowed: Set<String> = [
      "Package", "PackageDescription", "Target", "Product", "SwiftSetting", "LinkerSetting",
      "CSetting", "CXXSetting", "SupportedPlatform", "SwiftLanguageMode", "SwiftVersion",
      "MainActor", "true", "false", "nil", "self",
    ]
    let calls: Set<String> = [
      "library", "executable", "executableTarget", "testTarget", "target", "product",
      "macro", "plugin", "package", "systemLibrary", "binaryTarget", "iOS", "macOS", "tvOS",
      "visionOS", "watchOS", "macCatalyst", "copy", "process", "embedInCode", "defaultIsolation",
      "swiftLanguageMode", "linkedFramework", "linkedLibrary", "treatAllWarnings", "disableWarning",
      "headerSearchPath", "unsafeFlags", "when", "define", "enableUpcomingFeature",
      "enableExperimentalFeature", "byName", "branch", "revision", "upToNextMajor", "upToNextMinor",
    ]
    for s in syntax.statements {
      if let imp = s.item.as(ImportDeclSyntax.self) {
        guard imp.path.trimmedDescription == "PackageDescription", imp.attributes.isEmpty else {
          return nil
        }
        imported = true
        continue
      }
      guard let decl = s.item.as(VariableDeclSyntax.self), decl.attributes.isEmpty,
        decl.bindings.count == 1, let binding = decl.bindings.first,
        let name = binding.pattern.as(IdentifierPatternSyntax.self)?.identifier.text,
        binding.accessorBlock == nil, let body = binding.initializer?.value
      else { return nil }
      func check(_ node: Syntax) -> Bool {
        if let call = node.as(FunctionCallExprSyntax.self) {
          if let member = call.calledExpression.as(MemberAccessExprSyntax.self) {
            let method = member.declName.baseName.text
            guard calls.contains(method) else { return false }
            if [
              "macro", "plugin", "package", "systemLibrary", "binaryTarget", "unsafeFlags",
              "headerSearchPath",
            ].contains(method) {
              external = true
            }
          } else if call.calledExpression.trimmedDescription != "Package" {
            return false
          }
        } else if let ident = node.as(DeclReferenceExprSyntax.self) {
          if node.parent?.is(MemberAccessExprSyntax.self) == true,
            let member = node.parent?.as(MemberAccessExprSyntax.self),
            member.declName.id == ident.id
          {
            let key = ident.baseName.text
            guard
              calls.contains(key)
                || [
                  "error", "debug", "release", "self", "static", "dynamic",
                  "c", "cxx", "local", "yes", "no", "main", "neutral", "linux", "android",
                  "windows",
                ].contains(key)
                || key.range(of: #"^v[0-9_]+$"#, options: .regularExpression) != nil
            else { return false }
          } else if !bindings.contains(ident.baseName.text)
            && !allowed.contains(ident.baseName.text)
          {
            return false
          }
        } else if node.is(ClosureExprSyntax.self) || node.is(MacroExpansionExprSyntax.self)
          || node.is(ExpressionSegmentSyntax.self) || node.is(IfConfigDeclSyntax.self)
        {
          return false
        }
        return node.children(viewMode: .sourceAccurate).allSatisfy(check)
      }
      guard check(Syntax(body)) else { return nil }
      bindings.insert(name)
    }
    guard imported && bindings.contains("package") else { return nil }
    self.text = manifest
    self.hasExternalInputs = external
  }
}

struct GraphCache {
  let root: URL
  let compiler: String

  private struct Entry: Codable {
    let key: String
    let payload: Data
    let checksum: String
  }

  // A projection suffix is generated here in Peckish. Only the original
  // portion is user authored. Hash all the bytes, including that suffix.
  func dump(at package: URL, projection: TestPlan?, load: () throws -> Data) throws -> Data {
    let file = package.item("Package.swift")
    let names = try FileManager.default.contentsOfDirectory(atPath: package.path)
    guard getenv("PECKISH_NO_GRAPH_CACHE") == nil,
      !names.contains(where: { $0.hasPrefix("Package@swift-") && $0.hasSuffix(".swift") }),
      let bytes = try? Data(contentsOf: file)
    else { return try load() }
    var original = bytes
    if let projection, projection.partial, let suffix = try? projection.projectionSuffix(),
      bytes.suffix(suffix.count) == suffix
    {
      original = bytes.dropLast(suffix.count)
    }
    guard ManifestShape(original) != nil else {
      note("[peckish] Graph · uncached manifest")
      return try load()
    }
    let pins = (try? Data(contentsOf: package.item("Package.resolved"))).map(digest) ?? "-"
    let key = digest(try json(["graph-v1", compiler, digest(bytes), pins]))
    let dir = root.item("graphs")
    try directory(dir)
    return try locked(dir.item(key + ".lock")) {
      let file = dir.item(key + ".json")
      func validate() throws {
        guard (try? Data(contentsOf: package.item("Package.swift"))) == bytes,
          ((try? Data(contentsOf: package.item("Package.resolved"))).map(digest) ?? "-") == pins
        else { throw ChangedDuringBuild() }
      }
      if let saved = try? Data(contentsOf: file),
        let entry = try? JSONDecoder().decode(Entry.self, from: saved),
        entry.key == key, digest(entry.payload) == entry.checksum
      {
        try validate()
        note("[peckish] Graph · hit · \(key.prefix(12))")
        return entry.payload
      }
      let payload = try load()
      try validate()
      if let graph = try? JSONSerialization.jsonObject(with: payload) as? [String: Any],
        graph["targets"] is [[String: Any]]
      {
        let entry = Entry(key: key, payload: payload, checksum: digest(payload))
        try? json(entry).write(to: file, options: .atomic)
      }
      note("[peckish] Graph · evaluated · \(key.prefix(12))")
      return payload
    }
  }
}
