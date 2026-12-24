import SwiftParser
import SwiftSyntax

// Keep the directive groups in source order. A change to a nested block
// also changes the enclosing clause. Both must be active for a scoped result.
final class Conditions: SyntaxVisitor {
  private(set) var groups: [[String]] = []
  private(set) var bodies: [String] = []
  init(_ tree: SourceFileSyntax) {
    super.init(viewMode: .sourceAccurate)
    walk(tree)
  }
  override func visit(_ node: IfConfigDeclSyntax) -> SyntaxVisitorContinueKind {
    var group: [String] = []
    for clause in node.clauses {
      group.append(
        clause.poundKeyword.text + (clause.condition.map { " " + $0.trimmedDescription } ?? ""))
      bodies.append(clause.elements?.description ?? "")
    }
    groups.append(group)
    return .visitChildren
  }

  // Ask the configured Swift compiler which clauses it selects. Avoid
  // reimplementing canImport, availability, target and custom -D semantics.
  // The synthetic functions are appended to an in-memory reference document
  // only for the initial readiness check. They never appear in the real edit.
  func probe(_ nonce: String) -> (text: String, markers: [String]) {
    var text = ""
    var markers: [String] = []
    if bodies.count > 48 { return ("", []) }
    for group in groups {
      for keyword in group {
        let index = markers.count
        let marker = "peckishBranch\(index)_\(nonce)"
        text += "\(keyword)\nprivate func peckishArm\(index)_\(nonce)() { _ = \(marker) }\n"
        markers.append(marker)
      }
      text += "#endif\n"
    }
    return (text, markers)
  }
}
