import SwiftParser
import SwiftSyntax

// Compare syntax outside function bodies. Names find plausible callers, never
// prove the absence of dependents. Leave most declaration forms to the driver.
private final class StripFunctions: SyntaxRewriter {
  var functions: [String: [String]] = [:]
  var attributed: [String] = []
  override func visit(_ node: FunctionDeclSyntax) -> DeclSyntax {
    let signature = node.with(\.body, nil)
    let name = node.name.text
    if !node.attributes.isEmpty { attributed.append(node.trimmedDescription) }
    functions[name, default: []].append(signature.trimmedDescription)
    return DeclSyntax(signature)
  }
}

private final class RemoveFunctions: SyntaxRewriter {
  override func visit(_ node: FunctionDeclSyntax) -> DeclSyntax {
    // A fixed declaration keeps member boundaries, conditional structure
    // and containing scopes in the comparison.
    let stub = node.with(\.body, nil)
      .with(\.name, .identifier("_"))
      .with(\.attributes, [])
      .with(\.modifiers, [])
      .with(\.genericParameterClause, nil)
      .with(\.genericWhereClause, nil)
      .with(
        \.signature,
        FunctionSignatureSyntax(parameterClause: FunctionParameterClauseSyntax(parameters: [])))
    return DeclSyntax(stub)
  }
}

private func words(_ node: some SyntaxProtocol) -> [String] {
  node.tokens(viewMode: .sourceAccurate).map(\.text)
}

private struct Shape {
  let funcs: [String: [String]]
  let outsideFunctions: [String]
  let uncertain: Bool
  let attributed: [String]
  let conditions: Conditions
  init(_ tree: SourceFileSyntax) {
    let strip = StripFunctions()
    _ = strip.rewrite(tree)
    funcs = strip.functions
    outsideFunctions = words(RemoveFunctions().rewrite(tree))
    uncertain = tree.hasError
    attributed = strip.attributed
    conditions = Conditions(tree)
  }
}

struct Plan {
  var files: [String]
  let names: [String]
  let reasons: [String]
  let conditionalEdits: [String: Set<Int>]
}

struct Impact {
  private var original: [String: String]
  private var mentions: [String: Set<String>] = [:]
  private var shapes: [String: Shape] = [:]

  init(_ originals: [String: String]) {
    self.original = originals
    // Index plain Swift identifier tokens once. This excludes comments and
    // simple string literals. An identifier match can be a name collision.
    for (file, source) in originals {
      let tree = Parser.parse(source: source)
      for token in tree.tokens(viewMode: .sourceAccurate) {
        if case .identifier(let id) = token.tokenKind {
          mentions[id, default: []].insert(file)
        }
      }
    }
  }

  mutating func plan(_ edits: [String: String]) -> Plan {
    var changedBranches: [String: Set<Int>] = [:]
    var names = Set<String>()
    var reasons = Set<String>()
    let primary = Set(edits.keys)
    for (path, text) in edits {
      guard let base = original[path] else {
        reasons.insert("File outside target")
        continue
      }
      if shapes[path] == nil { shapes[path] = Shape(Parser.parse(source: base)) }
      guard let old = shapes[path] else { continue }
      let new = Shape(Parser.parse(source: text))
      if old.outsideFunctions != new.outsideFunctions {
        reasons.insert("Changes outside existing functions")
      }
      if old.uncertain || new.uncertain {
        reasons.insert("Swift syntax could not be parsed")
      }
      if old.attributed != new.attributed {
        reasons.insert("An attributed function changed")
      }
      if old.conditions.groups != new.conditions.groups {
        reasons.insert(
          "Conditional compilation directives changed. Check the relevant destinations")
      } else {
        for (i, pair) in zip(old.conditions.bodies, new.conditions.bodies).enumerated()
        where !pair.0.utf8.elementsEqual(pair.1.utf8) {
          changedBranches[path, default: []].insert(i)
        }
      }
      for name in Set(old.funcs.keys).union(new.funcs.keys) where old.funcs[name] != new.funcs[name]
      {
        names.insert(name)
        if mentions[name] == nil && old.funcs[name] != nil {
          reasons.insert("Name is absent from the identifier index")
        }
      }
    }
    let extra = names.reduce(into: Set<String>()) { set, name in
      set.formUnion(mentions[name] ?? [])
    }.subtracting(primary).sorted()
    let budget = max(0, maxChecked - primary.count)
    if extra.count > budget {
      reasons.insert("Possible callers exceed the \(maxChecked)-file budget")
    }
    return Plan(
      files: primary.sorted() + extra.prefix(budget), names: names.sorted(),
      reasons: reasons.sorted(), conditionalEdits: changedBranches)
  }
}
